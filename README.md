# Husbandry Tracker

A CaskAbove product. A local-only monitoring and husbandry-tracking system for a reptile
collection: environmental readings (temperature, humidity), device schedules (light, heat,
cooling), and care events (feeding, watering, cleaning) — all in one private dashboard that runs on
your own computer.

**[⬇ Download for Windows](https://github.com/caskabove/HusbandryTracker/releases/latest)**

No technical background needed — download `HusbandryTrackerSetup.exe` from the latest release above,
run it, and follow the prompts. Windows may show a "Windows protected your PC" warning the first
time, since this is a small open-source project without a paid code-signing certificate — click
**More info → Run anyway** to continue. Full setup and day-to-day usage instructions (adding
sensors and plugs, reading the dashboard, troubleshooting) are in
[`docs/USER_GUIDE.md`](docs/USER_GUIDE.md).

## What you need

- A Windows computer that stays on, near your animals (it listens for Govee sensors over
  Bluetooth — the closer, the more reliable).
- Govee **H5074** or **H5102** Bluetooth temp/humidity sensors, already set up in the Govee Home
  app.
- Optionally, TP-Link **Kasa** / **Tapo** smart plugs and power strips (recommended), found and
  controlled on your own Wi-Fi with no developer account (new, not yet tested on real hardware).
  See [How To: Add a Kasa or Tapo Plug](docs/HOWTO_ADD_KASA_TAPO_PLUG.md).
- Or Gosund and other Tuya plugs and power strips set up in the Smart Life / Tuya Smart app.
  Husbandry Tracker monitors them (on/off state and schedules) but doesn't switch them on or off in
  this version. They need a one-time setup step: export a Key File of your plugs' keys with a free
  community tool, then import it. See [How To: Add a Gosund (Tuya) Smart
  Plug](docs/HOWTO_ADD_GOSUND_PLUG.md).

See [`docs/USER_GUIDE.md`](docs/USER_GUIDE.md) for the complete walkthrough.

## Building from source

Husbandry Tracker is open source — clone the repo and run it directly with Python if you'd rather
not use the installer, or if you're on a platform other than Windows (note: Bluetooth/Tuya support
is currently only exercised on Windows).

```
git clone https://github.com/caskabove/HusbandryTracker.git
cd HusbandryTracker
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
python tray\install.py
```

See [`docs/USER_GUIDE.md`](docs/USER_GUIDE.md) §2–3 for details, including how to run each
component manually without the tray Supervisor.

### Local PyInstaller builds from an Anaconda-based venv

If your venv was created from Anaconda (for example `C:\ProgramData\anaconda3`), a local
`pyinstaller packaging/husbandrytracker.spec` build warns that it could not resolve `ffi.dll`,
`sqlite3.dll`, `liblzma.dll` and `LIBBZ2.dll`, and the built exes crash on import (`_ctypes`,
`_sqlite3`). This is not an app bug: Anaconda keeps those DLLs in `anaconda3\Library\bin`, which
PyInstaller does not search. CI builds (python.org Python 3.11 on `windows-latest`) are unaffected.

For a local test build, either build from a venv made with python.org Python, or copy those four
DLLs from `anaconda3\Library\bin` into the `dist` folder.

Don't run a locally built Supervisor against a copy of real data: it starts the Tuya plugin, which
can switch real plugs.

## Architecture

Husbandry Tracker's domain language and design decisions are documented as they're made:

- [`CONTEXT.md`](CONTEXT.md) — glossary of domain terms (Enclosure, Sensor, Plug, ...)
- [`docs/adr/`](docs/adr/) — architecture decision records, including why it's SQLite +
  local-only ([ADR 0001](docs/adr/0001-three-service-sqlite-architecture.md)), why Docker was
  dropped for local dev ([ADR 0002](docs/adr/0002-drop-docker-for-local-dev.md)), and how the
  Windows installer is packaged
  ([ADR 0018](docs/adr/0018-pyinstaller-innosetup-packaging.md)). The Windows installer is the supported install;
  `docker-compose.yml` remains as an optional, advanced way to run the web, ingest and Tuya
  processes (the Govee Bluetooth collector always runs on the host).

## License

Husbandry Tracker is free and open source under the
[GNU Affero General Public License v3.0 or later](LICENSE) (AGPL-3.0-or-later) — © 2026 CaskAbove.

In plain terms: you can use, change, and share it for free. If you modify it and share it with
others — including running a modified version that other people use over a network — you must
make your changes available under the same license.

Versions of the code published before 2026-10-16 were under the MIT License, and copies of those
versions keep that license. Third-party code bundled with the app (for example, Chart.js in
`web/static/`) keeps its own license.
