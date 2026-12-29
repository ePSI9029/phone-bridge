"""Собирает phone-bridge.zip для установки через Decky."""
import os
import zipfile

os.chdir(os.path.dirname(os.path.abspath(__file__)))
FILES = ["plugin.json", "package.json", "main.py", "README.md", "README.ru.md", "LICENSE", "THIRD_PARTY.md", "LICENSES/LGPL-2.1.txt", "dist/index.js",
         "server/server.py", "server/deck.py", "server/extra.py", "server/lag.py", "server/health.py", "server/pad.py", "server/frames.py", "server/mdns.py", "server/storage.py", "server/desktop.py", "server/x11.py", "server/index.html"]
with zipfile.ZipFile("phone-bridge.zip", "w", zipfile.ZIP_DEFLATED) as z:
    for f in FILES:
        z.write(f, "phone-bridge/" + f)
print("phone-bridge.zip готов")
