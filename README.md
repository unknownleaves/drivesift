<p align="center"><img src="assets/icon.png" width="128" alt="DriveSift icon"></p>

<h1 align="center">DriveSift</h1>
<p align="center">Find what's eating your drives, then delete it, shrink it or clean it up. For Windows 10 and 11.</p>

**What it does**
- **Overview:** one number for the space you can win back, a ring per drive, a treemap of where the space goes and your biggest files.
- **Scan drives:** finds every file over your limit (2 GB by default) on your HDDs, SSDs and **network drives**, with a live radar, speed graph and resource meters.
- **Network drives:** drives mapped in File Explorer (like `Z:`) show up by themselves. Add other shares (`\\NAS\Media`) in Settings. DriveSift uses your Windows sign-in and never asks for or stores passwords.
- **Review drive:** pick any drive, see its biggest folders as a treemap, open folders, and mark files or whole folders **Keep** or **Delete**. Nothing happens until you press **Apply**. Kept items stop being suggested.
- **Large files:** pick 2, 3, 5 or 10 GB and up. Click a file to see the folder it lives in, then move it to the Recycle Bin, delete it for good or shrink it.
- **Shrink videos:** uses the [VidShrink](https://github.com/unknownleaves/vidshrink) engine (two-pass H.264/H.265, GPU decoding), on local and network drives. You choose how much of the PC it may use: Background, Balanced or Full speed. Once the shrunk copy is checked, it **replaces the original in its place**, under the same name (as `.mp4`) and with the same date.
- **Temp cleaner:** Windows Update leftovers, temp folders, browser caches, crash dumps, thumbnail cache, the Recycle Bin.

## Safety

DriveSift is careful by design:

- **It works offline.** It never sends anything anywhere and has no tracking. The only download is FFmpeg, and only when you click **Get FFmpeg** (from gyan.dev, the same place VidShrink gets it).
- **No admin rights needed.** Folders that need them are shown as "Needs admin", with a button to restart as administrator if you want to.
- **The Recycle Bin is the default.** If a file is too big for the bin, Windows asks before deleting it for good. "Delete for good" always asks first.
- **Network drives have no Recycle Bin**, so removing or replacing a file there is permanent. DriveSift says so in red and asks before it does it.
- **Folders are protected too.** It won't delete a whole drive or share, your user folder, or any folder that is or holds a Windows or program folder.
- **Windows is off limits.** It refuses to remove `pagefile.sys`, `hiberfil.sys`, `swapfile.sys`, files marked as system files, and anything in `Windows`, `Program Files` or `ProgramData`. It never follows shortcuts, links or junctions into other folders.
- **Temp cleaning only removes files older than 2 days** by default, and skips files that are in use. For browsers it only touches **cache** folders, never cookies, passwords, history or bookmarks.
- **Shrinking keeps your original** until the new file has been checked (it opens and is the same length). Only then is the original replaced: sent to the Recycle Bin on this PC, or deleted (after asking) on a network drive. If the check fails, both files are kept.
- **There's a log** of everything removed: `%LOCALAPPDATA%\DriveSift\removed.log`.

## Light on your PC

- Scans run at background priority for both the CPU and the disk. They read folder listings only and never open your files.
- When idle, DriveSift uses no CPU: no timers run, and animations play only while something is moving and the window is visible.
- Shrinking runs FFmpeg at a lower Windows priority and limits it to a set number of CPU cores. You can change this mid-encode. It pauses during games, full-screen apps and on battery.
- If Windows' *Animation effects* is off, DriveSift doesn't animate either.

## Install

Open **PowerShell** (press Start, type `powershell`, press Enter), paste this and press Enter:

```powershell
irm https://raw.githubusercontent.com/unknownleaves/drivesift/main/install.ps1 | iex
```

This downloads the latest `DriveSift.exe` from [Releases](https://github.com/unknownleaves/drivesift/releases/latest) and installs it to `%LOCALAPPDATA%\Programs\DriveSift` (no admin needed). It **only installs the file if its SHA-256 checksum matches** the one published with the release. It also adds Start menu and Desktop shortcuts, then opens the app. Running the same command again updates or repairs it.

To uninstall, go to **Settings → Apps → Installed apps → DriveSift → Uninstall**. This removes the app, its shortcuts, settings and logs. FFmpeg is kept, because VidShrink shares it.

Windows SmartScreen may warn about an unrecognised app the first time it starts. Click **More info → Run anyway**.

## Run from source

1. Install **Python 3.10 or newer** from https://www.python.org/downloads/ (tick **"Add python.exe to PATH"**).
2. Download this repository (**Code → Download ZIP**) and unzip it.
3. Double-click **`Start DriveSift.bat`**. The first launch installs the interface library (PySide6-Essentials, about 80 MB).

**Make a standalone .exe:** double-click **`Build EXE.bat`**. You'll get `dist\DriveSift.exe`, which runs without Python.

Every push is also tested and built on a Windows machine by GitHub Actions. Open the **Actions** tab, pick a run, and download **DriveSift-exe** or **screenshots** under *Artifacts*.

## Publishing a new version (for the maintainer)

Raise `VERSION` at the top of `drivesift_core.py` (e.g. `0.1.1`) and push to `main`. GitHub Actions tests everything on Windows first. Only if every test passes does it publish release **v0.1.1** with `DriveSift.exe`, `SHA256SUMS.txt` and the source, then try `install.ps1` against it: install, run, uninstall. Pushes that don't change `VERSION` publish nothing.

## Project layout

| File | What it is |
|---|---|
| `drivesift.py` | The window and its six screens (PySide6 / Qt) |
| `ds_widgets.py` | Colours, fonts, stylesheet, icons, and the painted charts and animations |
| `drivesift_core.py` | Drive listing, scanning, temp categories, protection rules, Recycle Bin, settings |
| `shrink_engine.py` | Runs VidShrink's encoder with a CPU budget, pause-on-game and check-then-replace |
| `vidshrink_core.py` | The VidShrink engine, copied unchanged from [unknownleaves/vidshrink](https://github.com/unknownleaves/vidshrink) (v1.2.0, commit `256cfc9`). To update it, copy the new file over this one. |
| `assets/` | App icon (`drivesift.svg` → `drivesift.ico` via `tools/make_icon.py`) and fonts |
| `install.ps1` | The one-line installer (downloads the latest release and checks its checksum) |
| `tests/` | `test_core.py` covers the safety rules; `smoke_gui.py` opens every screen with sample data and takes screenshots |

**Fonts:** [Manrope](https://github.com/sharanda/manrope) and [JetBrains Mono](https://github.com/JetBrains/JetBrainsMono), both under the SIL Open Font License (see `assets/fonts/OFL-*.txt`), from the Google Fonts repository.

Settings are saved in `%LOCALAPPDATA%\DriveSift\settings.json`, and the last scan in `last_scan.json` next to it.
