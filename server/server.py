"""HTTP-сервер для телефона. Запускается из main.py системным Python, только стандартная библиотека.

Настройки приходят первой строкой stdin (чтобы ключ не был виден в списке процессов),
события уходят в stdout строками JSON. Когда stdin закрывается, сервер завершается.
"""
import hashlib
import hmac
import json
import mimetypes
import os
import re
import shutil
import ssl
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, quote, urlsplit

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import deck  # noqa: E402
import desktop  # noqa: E402
import extra  # noqa: E402
import health  # noqa: E402
import lag  # noqa: E402
import mdns  # noqa: E402
import storage  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
HOME = os.path.expanduser("~")
PICTURES = os.path.join(HOME, "Pictures")
UPLOADS = os.path.join(PICTURES, "Phone")
DOWNLOADS = os.path.join(HOME, "Downloads", "Phone")
MEDIA = {".mov", ".mp4", ".m4v", ".dng", ".heif"}
IMAGES = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".heic", ".avif"}
MAX_TEXT = 2_000_000
CSP = ("default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; img-src 'self' blob:; "
       "connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'")

keyboard = desktop.Keyboard()
mouse = desktop.Mouse()
out_lock = threading.Lock()


def event(**data):
    with out_lock:
        print(json.dumps(data, ensure_ascii=False), flush=True)


def steam(action, arg=""):
    """Просьба к Steam: её выполняет часть плагина внутри интерфейса Steam."""
    event(event="steam", action=action, arg=arg)


replies = {}
reply_lock = threading.Lock()


def ask_steam(action, timeout=3, more=""):
    """Вопрос к части плагина внутри Steam. Ответ приходит через stdin."""
    ident, box = os.urandom(6).hex(), [threading.Event(), None]
    with reply_lock:
        replies[ident] = box
    steam(action, ident + more)
    box[0].wait(timeout)
    with reply_lock:
        replies.pop(ident, None)
    return box[1]


def read_replies():
    for line in sys.stdin:
        try:
            msg = json.loads(line)
            with reply_lock:
                box = replies.get(msg["id"])
            if box:
                box[1] = json.loads(msg["data"])
                box[0].set()
        except (ValueError, KeyError, TypeError):
            continue


def photo_id(path):
    return hashlib.sha256(path.encode()).hexdigest()[:24]


def list_photos(limit=60):
    found = []

    def scan(folder, depth):
        try:
            entries = list(os.scandir(folder))
        except OSError:
            return
        for e in entries:
            if e.name.startswith(".") or e.is_symlink():
                continue
            if e.is_dir():
                if depth and e.name != "thumbnails":
                    scan(e.path, depth - 1)
            elif os.path.splitext(e.name)[1].lower() in IMAGES:
                found.append((e.stat().st_mtime, e.path))

    scan(PICTURES, 3)
    users = os.path.join(HOME, ".local/share/Steam/userdata")
    for user in os.listdir(users) if os.path.isdir(users) else []:
        scan(os.path.join(users, user, "760/remote"), 2)
    found.sort(reverse=True)
    return [(photo_id(p), p, t) for t, p in found[:limit]]


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "PhoneBridge"
    sys_version = ""
    timeout = 60
    disable_nagle_algorithm = True  # иначе тачпад отвечает рывками

    def log_message(self, *args):
        pass  # в адресах есть ключ, поэтому запросы не записываем

    def setup(self):
        if self.server.tls:
            self.request.settimeout(10)
            self.request = self.server.tls.wrap_socket(self.request, server_side=True)
        super().setup()

    def reply(self, code, body=b"", ctype="application/json; charset=utf-8", **headers):
        if isinstance(body, (dict, list)):
            body = json.dumps(body, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.common(**headers)
        self.end_headers()
        self.wfile.write(body)

    def common(self, **headers):
        for k, v in {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff",
                     "Referrer-Policy": "no-referrer", "Content-Security-Policy": CSP, **headers}.items():
            self.send_header(k.replace("_", "-"), v)

    def fail(self, code, message):
        self.close_connection = True  # тело запроса могло остаться непрочитанным
        self.reply(code, {"error": message}, Connection="close")

    def body(self):
        size = int(self.headers.get("Content-Length") or 0)
        if not 0 <= size <= MAX_TEXT:
            raise ValueError("Слишком большой текст")
        return self.rfile.read(size)

    def handle_request(self):
        url = urlsplit(self.path)
        q = {k: v[0] for k, v in parse_qs(url.query).items()}
        route = (self.command, url.path)
        try:
            if route == ("GET", "/"):
                with open(os.path.join(HERE, "index.html"), "rb") as f:
                    return self.reply(200, f.read(), "text/html; charset=utf-8")
            if not url.path.startswith("/api/"):
                return self.fail(404, "Не найдено")
            token = self.headers.get("X-Token") or q.get("t", "")
            if route == ("POST", "/api/pair"):
                return self.pair(token)
            self.device = self.server.devices.check(token)
            if not self.device:
                return self.fail(401, "Отсканируйте QR-код на Steam Deck ещё раз")
            self.server.seen(self.headers.get("User-Agent", ""))
            action = {
                ("GET", "/api/clipboard"): self.clip_get, ("POST", "/api/clipboard"): self.clip_set,
                ("POST", "/api/type"): self.type_text, ("POST", "/api/key"): self.press,
                ("POST", "/api/mouse"): self.pointer, ("POST", "/api/media"): self.media,
                ("GET", "/api/status"): self.status, ("GET", "/api/games"): self.games,
                ("GET", "/api/art"): self.art, ("POST", "/api/launch"): self.launch,
                ("GET", "/api/files"): self.files, ("GET", "/api/file"): self.file,
                ("POST", "/api/screenshot"): self.screenshot, ("POST", "/api/open"): self.open_link,
                ("POST", "/api/power"): self.power, ("GET", "/api/phrases"): self.phrases_get,
                ("POST", "/api/phrases"): self.phrases_set,
                ("GET", "/api/running"): self.running, ("POST", "/api/lag"): self.lag, ("POST", "/api/close"): self.close_game,
                ("GET", "/api/health"): self.health, ("POST", "/api/cooling"): self.cooling, ("GET", "/api/cooling"): self.cooling_get,
                ("GET", "/api/pad"): self.pad, ("POST", "/api/pad"): self.pad_set,
                ("GET", "/api/downloads"): self.downloads, ("POST", "/api/downloads"): self.downloads_set,
                ("GET", "/api/saves"): self.saves, ("GET", "/api/save"): self.save_get,
                ("PUT", "/api/save"): self.save_put, ("GET", "/api/screen"): self.screen,
                ("GET", "/api/player"): self.player, ("POST", "/api/player"): self.player_set,
                ("GET", "/api/control"): self.control, ("POST", "/api/control"): self.control_set,
                ("GET", "/api/notes"): self.notes, ("POST", "/api/notes"): self.notes_set,
                ("GET", "/api/disk"): self.disk, ("POST", "/api/disk"): self.disk_set,
                ("GET", "/api/speed"): self.speed_down, ("PUT", "/api/speed"): self.speed_up,
                ("GET", "/api/address"): self.address,
                ("GET", "/api/devices"): self.devices, ("POST", "/api/devices"): self.devices_set,
                ("PUT", "/api/upload"): self.upload, ("GET", "/api/photos"): self.photos,
                ("GET", "/api/photo"): self.photo,
            }.get(route)
            if not action:
                return self.fail(404, "Не найдено")
            action(q)
        except (ConnectionError, TimeoutError, ssl.SSLError):
            self.close_connection = True
        except (ValueError, TypeError, AttributeError, KeyError) as e:
            self.fail(400, str(e) or "Неверный запрос")
        except desktop.DesktopError as e:
            self.fail(503, str(e))
        except Exception as e:
            print(f"{url.path}: {type(e).__name__}: {e}", file=sys.stderr, flush=True)
            self.fail(500, "Ошибка на Steam Deck")

    do_GET = do_POST = do_PUT = handle_request

    def clip_get(self, q):
        text = desktop.get_clipboard()
        if q.get("raw"):
            return self.reply(200, text.encode(), "text/plain; charset=utf-8")
        self.reply(200, {"text": text})

    def clip_set(self, q):
        raw = self.body()
        if "json" in self.headers.get("Content-Type", ""):
            text = json.loads(raw)["text"]
        else:
            text = raw.decode("utf-8")
        if not isinstance(text, str):
            raise ValueError("Нужен текст")
        desktop.set_clipboard(text)
        self.reply(200, {"ok": True})

    def type_text(self, q):
        data = json.loads(self.body())
        text, back = str(data.get("text", "")), int(data.get("back", 0))
        if len(text) > 10_000 or not 0 <= back <= 10_000:
            raise ValueError("Слишком длинный текст: отправьте его через буфер обмена")
        keyboard.type("".join(c for c in text if c in "\n\t" or c.isprintable() or c == "\u200d"), back)
        self.reply(200, {"ok": True})

    def press(self, q):
        data = json.loads(self.body())
        if data.get("mods") or data.get("combo"):
            keyboard.combo(data["key"], list(data.get("mods", [])))
        else:
            keyboard.key(data.get("key"))
        self.reply(200, {"ok": True})

    def pointer(self, q):
        actions = json.loads(self.body())
        if not isinstance(actions, list) or len(actions) > 200:
            raise ValueError("Неверный запрос")
        mouse.handle(actions)
        self.reply(200, {"ok": True})

    def media(self, q):
        action = json.loads(self.body()).get("action")
        self.reply(200, desktop.play_pause(keyboard) if action == "play" else desktop.volume(action))

    def upload(self, q):
        size = int(self.headers.get("Content-Length") or -1)
        if size < 0:
            return self.fail(411, "Неизвестен размер файла")
        if q.get("dir"):
            folder = deck.resolve(q["dir"])
            if not os.path.isdir(folder):
                raise ValueError("Папка не найдена")
        else:
            ext = os.path.splitext(q.get("name", ""))[1].lower()
            folder = UPLOADS if ext in IMAGES | MEDIA else DOWNLOADS
            os.makedirs(folder, exist_ok=True)
        if not os.access(folder, os.W_OK):
            return self.fail(403, "В эту папку нельзя записывать")
        if size > shutil.disk_usage(folder).free - 500_000_000:
            return self.fail(507, "На Steam Deck мало места")
        name = re.sub(r'[\x00-\x1f\x7f/\\:*?"<>|]', "_", q.get("name", "")).strip(". ")
        stem, ext = os.path.splitext(name or "file")
        stem, ext = stem.encode()[:150].decode("utf-8", "ignore") or "file", ext[:20]
        tmp = os.path.join(folder, f".{os.urandom(8).hex()}.part")
        try:
            with open(tmp, "xb") as f:
                self.receive(f, size)
            for n in range(1, 10_000):
                final = f"{stem}{'' if n == 1 else f' ({n})'}{ext}"
                try:
                    place(tmp, os.path.join(folder, final))
                    break
                except FileExistsError:
                    continue
            else:
                raise desktop.DesktopError("Слишком много файлов с таким именем")
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)
        event(event="upload", name=final)
        self.reply(200, {"name": final, "folder": os.path.relpath(folder, HOME) if folder.startswith(HOME + "/") else folder})

    def photos(self, q):
        items = list_photos()
        self.server.photo_paths = {i: p for i, p, _ in items}
        self.reply(200, [{"id": i, "name": os.path.basename(p), "time": int(t)} for i, p, t in items])

    def photo(self, q):
        path = self.server.photo_paths.get(q.get("id", ""))
        if not path or not os.path.isfile(path):
            return self.fail(404, "Фото не найдено")
        if q.get("thumb"):
            small = os.path.join(os.path.dirname(path), "thumbnails", os.path.basename(path))
            if os.path.isfile(small):
                path = small
        self.send_file(path, q.get("download"))

    def send_file(self, path, download=False):
        with open(path, "rb") as f:
            size = os.fstat(f.fileno()).st_size
            self.send_response(200)
            self.send_header("Content-Type", mimetypes.guess_type(path)[0] or "application/octet-stream")
            self.send_header("Content-Length", str(size))
            kind = "attachment" if download else "inline"
            self.common(Content_Disposition=f"{kind}; filename*=UTF-8''{quote(os.path.basename(path))}")
            self.end_headers()
            left = size
            while left and (chunk := f.read(min(left, 1 << 20))):
                self.wfile.write(chunk)
                left -= len(chunk)

    def pair(self, code):
        if not hmac.compare_digest(code.encode(), self.server.devices.code.encode()):
            return self.fail(401, "Отсканируйте QR-код на Steam Deck ещё раз")
        agent = self.headers.get("User-Agent", "")
        name = next((n for n in ("iPhone", "iPad", "Android") if n in agent), "Устройство")
        self.body()
        token, name = self.server.devices.add(name)
        self.reply(200, {"token": token, "name": name})

    def devices(self, q):
        self.reply(200, self.server.devices.listing(self.device))

    def devices_set(self, q):
        data = json.loads(self.body())
        if data.get("action") == "key":
            token, name = self.server.devices.add("Быстрые команды")
            return self.reply(200, {"token": token, "name": name})
        self.server.devices.revoke(data["id"])
        self.reply(200, {"ok": True})

    def address(self, q):
        scheme = "https" if self.server.tls else "http"
        self.reply(200, {"url": f"{scheme}://{self.server.name}:{self.server.server_port}/"})

    def notes(self, q):
        try:
            with open(self.server.notes, encoding="utf-8") as f:
                self.reply(200, json.load(f))
        except FileNotFoundError:
            self.reply(200, {})

    def notes_set(self, q):
        data = json.loads(self.body())
        game, text = data["id"], data["text"]
        if not isinstance(game, str) or not game.isdigit() or not isinstance(text, str) or len(text) > 50_000:
            raise ValueError("Заметка слишком длинная")
        with phrases_lock:
            try:
                with open(self.server.notes, encoding="utf-8") as f:
                    notes = json.load(f)
            except FileNotFoundError:
                notes = {}
            if text.strip():
                notes[game] = text
            else:
                notes.pop(game, None)
            tmp = self.server.notes + ".tmp"
            with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as f:
                json.dump(notes, f, ensure_ascii=False)
            os.replace(tmp, self.server.notes)
        self.reply(200, {"ok": True})

    def disk(self, q):
        def names(ids):
            return (ask_steam("names", 3, ":" + ",".join(ids)) or {}) if ids else {}
        self.reply(200, storage.report(names, bool(q.get("fresh"))))

    def disk_set(self, q):
        data = json.loads(self.body())
        kind, ident = str(data["kind"]), str(data["id"])
        if kind == "game":
            if ident not in {g["id"] for g in storage.installed()[2]}:
                raise ValueError("Игра не найдена")
            steam("url", "steam://uninstall/" + ident)
            return self.reply(200, {"note": "Подтвердите удаление на экране Deck"})
        with restore_lock:
            result = storage.remove(kind, ident)
        self.reply(200, result)

    def speed_down(self, q):
        block = os.urandom(1 << 20)
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", str(20 << 20))
        self.common()
        self.end_headers()
        for _ in range(20):
            self.wfile.write(block)

    def speed_up(self, q):
        size = int(self.headers.get("Content-Length") or 0)
        if not 0 < size <= 50 << 20:
            raise ValueError("Неверный размер")
        with open(os.devnull, "wb") as f:
            self.receive(f, size)
        self.reply(200, {"ok": True})

    def running(self, q):
        self.reply(200, [{k: r[k] for k in ("id", "name", "seconds")} for r in extra.running()])

    def lag(self, q):
        self.reply(200, lag.check(ask_steam))

    def health(self, q):
        self.reply(200, self.server.checks.report())

    def cooling(self, q):
        self.server.checks.start_cooling()
        self.reply(200, {"ok": True})

    def cooling_get(self, q):
        self.reply(200, self.server.checks.load or {})

    def pad(self, q):
        self.reply(200, self.server.checks.view_pad())

    def pad_set(self, q):
        if json.loads(self.body()).get("on"):
            self.server.checks.start_pad()
        else:
            self.server.checks.stop_pad()
        self.reply(200, {"ok": True})

    def close_game(self, q):
        data = json.loads(self.body())
        game = str(data["id"])
        if not any(r["id"] == game for r in extra.running()):
            raise desktop.DesktopError("Игра уже закрыта")
        if data.get("force"):
            extra.kill_game(game)
        else:
            steam("terminate", game)
        self.reply(200, {"ok": True})

    def downloads(self, q):
        state = ask_steam("state")
        self.reply(200, {"available": state is not None, **((state or {}).get("downloads") or {})})

    def downloads_set(self, q):
        action = json.loads(self.body()).get("action")
        if action not in ("pause", "resume"):
            raise ValueError("Неизвестное действие")
        steam("downloads", action)
        self.reply(200, {"ok": True})

    def saves(self, q):
        self.reply(200, extra.saves())

    def game_name(self, q):
        game = q.get("id", "")
        known = deck.games()
        if game not in known:
            raise ValueError("Игра не найдена")
        return game, known[game]["name"]

    def save_get(self, q):
        path = extra.pack_saves(*self.game_name(q), extra.CACHE)
        try:
            self.send_file(path, True)
        finally:
            os.unlink(path)

    def save_put(self, q):
        game, name = self.game_name(q)
        size = int(self.headers.get("Content-Length") or -1)
        if size < 0:
            return self.fail(411, "Неизвестен размер файла")
        os.makedirs(extra.CACHE, exist_ok=True)
        if size > shutil.disk_usage(extra.CACHE).free - 500_000_000:
            return self.fail(507, "На Steam Deck мало места")
        tmp = os.path.join(extra.CACHE, os.urandom(8).hex() + ".upload")
        try:
            with open(tmp, "xb") as f:
                self.receive(f, size)
            with restore_lock:
                result = extra.restore_saves(game, name, tmp)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)
        self.reply(200, result)

    def receive(self, f, left):
        while left:
            chunk = self.rfile.read(min(left, 1 << 20))
            if not chunk:
                raise ConnectionError
            f.write(chunk)
            left -= len(chunk)

    def screen(self, q):
        self.reply(200, extra.screen(), "image/jpeg")

    def player(self, q):
        self.reply(200, {"player": extra.player()})

    def player_set(self, q):
        data = json.loads(self.body())
        extra.player(str(data["action"]), data.get("value", 0))
        self.reply(200, {"ok": True})

    def control(self, q):
        state = None if desktop.kde() else ask_steam("state", 1.5)
        value = (state or {}).get("brightness")
        self.reply(200, {**self.server.sleep.state(), "outputs": extra.outputs(),
                         "brightness": value if value is not None else extra.brightness()})

    def control_set(self, q):
        data = json.loads(self.body())
        if "brightness" in data:
            extra.set_brightness(data["brightness"], steam)
        if "output" in data:
            extra.set_output(data["output"])
        if "awake" in data:
            self.server.sleep.awake = bool(data["awake"])
        if "timer" in data:
            self.server.sleep.set_timer(data["timer"])
        self.reply(200, self.server.sleep.state())

    def status(self, q):
        self.reply(200, deck.status())

    def games(self, q):
        self.server.games = deck.games()
        items = sorted(self.server.games.items(), key=lambda g: (-g[1]["played"], g[1]["name"].lower()))
        self.reply(200, [{"id": i, "name": g["name"], "art": bool(g["art"])} for i, g in items])

    def art(self, q):
        game = self.server.games.get(q.get("id", ""))
        if not game or not game["art"] or not os.path.isfile(game["art"]):
            return self.fail(404, "Нет обложки")
        self.send_file(game["art"])

    def launch(self, q):
        game = str(json.loads(self.body()).get("id", ""))
        if game not in (self.server.games or deck.games()):
            raise ValueError("Игра не найдена")
        steam("url", "steam://rungameid/" + game)
        self.reply(200, {"ok": True})

    def files(self, q):
        self.reply(200, deck.list_dir(q.get("path", "")))

    def file(self, q):
        path = deck.resolve(q.get("path", "/"))
        if not os.path.isfile(path):
            return self.fail(404, "Файл не найден")
        self.send_file(path, True)

    def screenshot(self, q):
        path = deck.screenshot()
        self.server.photo_paths = {**self.server.photo_paths, photo_id(path): path}
        self.reply(200, {"id": photo_id(path), "name": os.path.basename(path)})

    def open_link(self, q):
        deck.open_url(json.loads(self.body())["url"], steam)
        self.reply(200, {"ok": True})

    def power(self, q):
        action = json.loads(self.body()).get("action")
        # Сначала отвечаем: после сна или выключения ответить уже не получится.
        if action not in ("suspend", "restart", "shutdown"):
            raise ValueError("Неизвестное действие")
        self.reply(200, {"ok": True})
        time.sleep(0.3)
        try:
            deck.power(action, steam)
        except Exception as e:
            print(f"power: {e}", file=sys.stderr, flush=True)

    def phrases_get(self, q):
        try:
            with open(self.server.phrases, encoding="utf-8") as f:
                self.reply(200, json.load(f))
        except (FileNotFoundError, ValueError):
            self.reply(200, [])

    def phrases_set(self, q):
        items = json.loads(self.body())
        if not isinstance(items, list) or len(items) > 100 or \
                not all(isinstance(x, str) and 0 < len(x) <= 2000 for x in items):
            raise ValueError("Слишком много фраз или слишком длинная фраза")
        with phrases_lock:
            tmp = self.server.phrases + ".tmp"
            with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as f:
                json.dump(items, f, ensure_ascii=False)
            os.replace(tmp, self.server.phrases)
        self.reply(200, items)


phrases_lock = threading.Lock()
restore_lock = threading.Lock()


def place(tmp, final):
    """Даёт файлу имя, не перезаписывая существующий. На exFAT нет жёстких ссылок, там бронируем имя."""
    try:
        os.link(tmp, final)
    except FileExistsError:
        raise
    except OSError:
        os.close(os.open(final, os.O_CREAT | os.O_EXCL, 0o644))
        os.replace(tmp, final)


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    photo_paths = {}
    games = {}
    last_event = 0

    def __init__(self, addr, token, tls, folder):
        super().__init__(addr, Handler)
        self.tls = tls
        self.phrases = os.path.join(folder, "phrases.json")
        self.notes = os.path.join(folder, "notes.json")
        self.name = mdns.host_name()
        self.devices = extra.Devices(os.path.join(folder, "devices.json"), token, lambda code: event(event="code", code=code))
        self.sleep = extra.Sleep(keyboard, steam)
        self.checks = health.Checks(os.path.join(folder, "checks.json"), ask_steam, steam)

    def seen(self, agent):
        now = time.monotonic()
        if now - self.last_event > 2 or not self.last_event:
            self.last_event = now
            name = next((n for n in ("iPhone", "iPad", "Android") if n in agent), "Устройство")
            event(event="seen", name=name)

    def handle_error(self, request, client_address):
        e = sys.exc_info()[1]
        if not isinstance(e, (OSError, ssl.SSLError)):
            print(f"{type(e).__name__}: {e}", file=sys.stderr, flush=True)


def tls_context(folder, ip):
    name = mdns.host_name()
    cert, key = os.path.join(folder, f"cert-{name}-{ip}.pem"), os.path.join(folder, f"key-{name}-{ip}.pem")
    if not (os.path.exists(cert) and os.path.exists(key)):
        old = os.umask(0o077)
        try:
            subprocess.run(["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1",
                            "-nodes", "-days", "800", "-subj", "/CN=Steam Deck Phone Bridge",
                            "-addext", f"subjectAltName=DNS:{name},IP:{ip}", "-addext", "extendedKeyUsage=serverAuth",
                            "-keyout", key, "-out", cert], check=True, capture_output=True)
        finally:
            os.umask(old)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(cert, key)
    return ctx


def main():
    cfg = json.loads(sys.stdin.readline())
    tls = tls_context(cfg["dir"], cfg["ip"]) if cfg.get("https") else None
    for port in range(cfg["port"], cfg["port"] + 10):
        try:
            server = Server((cfg.get("bind", "0.0.0.0"), port), cfg["token"], tls, cfg["dir"])
            break
        except OSError as e:
            error = e
    else:
        raise error
    shutil.rmtree(extra.CACHE, ignore_errors=True)  # остатки прерванных передач
    threading.Thread(target=server.serve_forever, daemon=True).start()
    if cfg.get("mdns", True):
        mdns.Responder(server.name)
    event(event="ready", port=port, name=server.name)
    read_replies()


if __name__ == "__main__":
    main()
