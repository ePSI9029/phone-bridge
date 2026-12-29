# Phone Bridge

[Русский](README.ru.md)

A Decky Loader plugin that connects a phone to the Steam Deck over your home Wi-Fi with a QR code. Nothing to install on the phone: it runs in the browser. Tested in Safari and Chrome.

> **The code of this plugin was written with AI (Claude).** For that reason it is not in the Decky plugin store. You are welcome to read the source before installing: the server is a handful of files in `server`.

| Touchpad | Deck |
|---|---|
| ![Touchpad tab](docs/touchpad.png) | ![Deck tab](docs/deck.png) |

## Features
- **Keyboard and touchpad:** type and move the cursor from the phone, key combinations, saved phrases, live Deck screen at about one frame per second.
- **Clipboard:** both directions, with one tap. Browsers do not let web pages sync the clipboard in the background.
- **Files:** send photos and any files to the Deck, download files from it.
- **Games:** start and close games, Steam downloads, notes, download and restore save archives.
- **Deck:** battery, temperature, Wi-Fi, disk usage, brightness, sound output, media player, screenshots, sleep timer, sleep, restart, shut down.
- **Why is it lagging?** A button next to the running game: 10 seconds of measurements (frame rate, temperature, power, GPU, CPU, memory, disk, background programs), then the cause and advice in plain words. The frame rate is only available in Game Mode.
- **Deck health:** battery wear, SSD condition, file system errors and free space, plus a 40-second cooling test and a live stick and button test shown on the phone. Useful when buying or selling a Deck.
- **English and Russian.** The phone language decides.

## Install
1. Download `phone-bridge.zip` from the Releases page.
2. In Decky settings turn on developer mode and choose "Install plugin from ZIP".
3. Open Phone Bridge in Decky, turn on "Phone connection" and scan the QR code with the phone.

Updates are installed the same way, by hand. If the page does not open, turn off "Permanent address" and scan again.

## Security
- **The QR code gives almost full control of the Deck:** input, clipboard, files in the home folder, games and power. Do not show it to people you do not trust.
- Every phone gets its own key and can be removed separately. The Deck stores only hashes of these keys.
- **Without HTTPS the traffic is not encrypted.** Turn on "Encryption (HTTPS)" or turn the plugin off on networks you do not trust. The certificate is self-signed, so the browser warns once.
- The server listens on port 8787 on all network interfaces while the plugin is on. Do not forward this port to the internet.
- Hidden files and `~/homebrew` are not shown. Saved phrases and notes are stored as plain text.
- The plugin does not run as root and does not contact any external server.

## Known limits
- Tested mostly in Game Mode on one Steam Deck. Desktop Mode support exists, but the live screen, links and power actions there are untested.
- After restoring saves, Steam Cloud may ask which version to keep.
- In Desktop Mode, characters outside the US and Russian layouts are pasted with Ctrl+V, which some terminals ignore.

## Build
`npm install && npm run pack` creates `phone-bridge.zip`. Code comments are in Russian.

## License
MIT, see [LICENSE](LICENSE). Bundled libraries are listed in [THIRD_PARTY.md](THIRD_PARTY.md).
