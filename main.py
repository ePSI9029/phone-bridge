import asyncio
import json
import os
import socket
import subprocess
import threading
import time

import decky

PORT = 8787
SETTINGS = os.path.join(decky.DECKY_PLUGIN_SETTINGS_DIR, "settings.json")


def local_ip():
    """Адрес в домашней сети: сначала Wi-Fi и кабель, чтобы не показать адрес VPN."""
    try:
        out = subprocess.run(["/usr/bin/ip", "-j", "-4", "addr", "show", "up", "scope", "global"],
                             capture_output=True, timeout=3, env=clean_env()).stdout
        for link in json.loads(out):
            if link.get("ifname", "").startswith(("wl", "en", "eth")):
                for a in link.get("addr_info", []):
                    return a["local"]
    except Exception as e:
        decky.logger.warning(f"ip addr: {e}")
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("192.0.2.1", 9))  # пакеты не отправляются, только выбирается маршрут
        return s.getsockname()[0]
    except OSError:
        return None
    finally:
        s.close()


def clean_env():
    """Decky собран PyInstaller: его LD_LIBRARY_PATH ломает системные программы."""
    env = {k: v for k, v in os.environ.items() if not k.startswith(("LD_", "PYTHON", "_PYI", "_MEI"))}
    runtime = f"/run/user/{os.getuid()}"
    env.update(HOME=decky.DECKY_USER_HOME, PATH="/usr/bin:/bin", LANG="C.UTF-8",
               XDG_RUNTIME_DIR=runtime, DBUS_SESSION_BUS_ADDRESS=f"unix:path={runtime}/bus")
    return env


class Plugin:
    async def _main(self):
        self.lock = asyncio.Lock()
        self.proc = None
        self.port = None
        self.error = None
        self.seen = 0
        self.device = None
        self.ip = None
        self.name = None
        self.cfg = {"enabled": False, "https": False, "by_name": True, "token": ""}
        try:
            with open(SETTINGS) as f:
                self.cfg.update(json.load(f))
        except FileNotFoundError:
            pass
        except ValueError as e:
            decky.logger.error(f"settings: {e}")
        if not self.cfg["token"]:
            self.cfg["token"] = os.urandom(16).hex()
            self._save()
        if self.cfg["enabled"]:
            async with self.lock:
                await self._start()

    async def _unload(self):
        await asyncio.to_thread(self._stop)

    def _save(self):
        tmp = SETTINGS + ".tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump(self.cfg, f)
        os.replace(tmp, SETTINGS)

    async def _start(self):
        await asyncio.to_thread(self._stop)
        self.error = None
        self.ip = await asyncio.to_thread(local_ip)
        if not self.ip:
            self.error = "no-network"
            return
        ready = asyncio.Event()
        loop = asyncio.get_running_loop()
        proc = subprocess.Popen(
            ["/usr/bin/python3", "-I", "-u", os.path.join(decky.DECKY_PLUGIN_DIR, "server", "server.py")],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8",
            env=clean_env(), cwd=decky.DECKY_USER_HOME)
        self.proc = proc
        proc.stdin.write(json.dumps({"token": self.cfg["token"], "https": self.cfg["https"], "port": PORT,
                                     "ip": self.ip, "dir": decky.DECKY_PLUGIN_SETTINGS_DIR}) + "\n")
        proc.stdin.flush()

        def read_events():
            for line in proc.stdout:
                try:
                    e = json.loads(line)
                except ValueError:
                    continue
                if e["event"] == "ready":
                    self.port, self.name = e["port"], e["name"]
                    loop.call_soon_threadsafe(ready.set)
                elif e["event"] == "seen":
                    self.seen, self.device = time.monotonic(), e["name"]
                elif e["event"] == "steam":
                    asyncio.run_coroutine_threadsafe(decky.emit("steam", e["action"], e["arg"]), loop)
                elif e["event"] == "code":
                    loop.call_soon_threadsafe(self._new_code, e["code"])
                elif e["event"] == "upload":
                    asyncio.run_coroutine_threadsafe(decky.emit("upload", e["name"]), loop)

        def read_errors():
            for line in proc.stderr:
                decky.logger.error("server: " + line.rstrip())

        threading.Thread(target=read_events, daemon=True).start()
        threading.Thread(target=read_errors, daemon=True).start()
        try:
            await asyncio.wait_for(ready.wait(), 10)
        except asyncio.TimeoutError:
            await asyncio.to_thread(self._stop)
            self.error = "no-start"

    def _new_code(self, code):
        """Сервер отключил телефон и выдал новый QR-код."""
        self.cfg["token"] = code
        self._save()

    async def steam_reply(self, ident: str, data: str):
        proc = self.proc
        if proc and proc.poll() is None:
            try:
                proc.stdin.write(json.dumps({"id": ident, "data": data}) + "\n")
                proc.stdin.flush()
            except OSError:
                pass

    def _stop(self):
        proc, self.proc, self.port, self.seen = self.proc, None, None, 0
        if proc:
            proc.terminate()
            try:
                proc.wait(3)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()

    async def get_status(self):
        async with self.lock:
            if self.cfg["enabled"]:
                ip = await asyncio.to_thread(local_ip)
                # Сертификат выдан на конкретный адрес, поэтому при смене сети перезапускаемся.
                if ip and (ip != self.ip or not self.proc or self.proc.poll() is not None) and not (self.error and ip == self.ip):
                    await self._start()
                elif not ip:
                    self.error = "no-network"
                    self.ip = None
            running = bool(self.proc and self.proc.poll() is None and self.port and self.ip)
            scheme = "https" if self.cfg["https"] else "http"
            address = f"{scheme}://{self.name if self.cfg['by_name'] else self.ip}:{self.port}/" if running else None
            return {
                "enabled": self.cfg["enabled"], "https": self.cfg["https"], "by_name": self.cfg["by_name"], "error": self.error,
                "address": address, "url": f"{address}#{self.cfg['token']}" if running else None,
                "device": self.device if self.seen and time.monotonic() - self.seen < 15 else None,
            }

    async def _apply(self, **changes):
        async with self.lock:
            if "token" in changes:  # новый QR-код отключает все телефоны
                await asyncio.to_thread(self._stop)
                try:
                    os.unlink(os.path.join(decky.DECKY_PLUGIN_SETTINGS_DIR, "devices.json"))
                except FileNotFoundError:
                    pass
            self.cfg.update(changes)
            self._save()
            if self.cfg["enabled"]:
                await self._start()
            else:
                await asyncio.to_thread(self._stop)
                self.error = None
        return await self.get_status()

    async def set_enabled(self, value: bool):
        return await self._apply(enabled=bool(value))

    async def set_https(self, value: bool):
        return await self._apply(https=bool(value))

    async def set_by_name(self, value: bool):
        self.cfg["by_name"] = bool(value)
        self._save()
        return await self.get_status()

    async def reset_access(self):
        return await self._apply(token=os.urandom(16).hex())
