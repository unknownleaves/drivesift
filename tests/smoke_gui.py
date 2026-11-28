"""GUI smoke test: builds sample drives out of *sparse* files (they look big but use no disk space),
scans them with the real scanner, opens every screen and saves screenshots to $SCREENSHOT_DIR.

Runs on Windows in GitHub Actions, and anywhere with QT_QPA_PLATFORM=offscreen.
Nothing outside a temporary folder is read, changed or deleted.
"""
import os
import shutil
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import drivesift_core as ds  # noqa: E402

GB = ds.GB
SHOTS = os.environ.get("SCREENSHOT_DIR")
TMP = tempfile.mkdtemp(prefix="drivesift_test_")
os.environ["LOCALAPPDATA"] = os.path.join(TMP, "appdata")  # settings, logs: keep them inside the test folder
os.makedirs(os.environ["LOCALAPPDATA"], exist_ok=True)

import drivesift as app  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402


class QTest:
    """Waits while letting background threads run (time.sleep releases Python's lock; on Windows
    QTest.qWait may not, which starves the threads that read folders)."""

    @staticmethod
    def qWait(ms):
        end = time.monotonic() + ms / 1000
        while time.monotonic() < end:
            QApplication.processEvents()
            time.sleep(0.01)

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sparse  # noqa: E402

SAMPLE = {
    "C": [("Users/Ana/VMs/Ubuntu/Ubuntu-dev.vhdx", 48.2, 3), ("Users/Ana/Videos/2025/Wedding/RAW/Wedding_ceremony_4K.mov",
          21.7, 240), ("hiberfil.sys", 12.8, 0.1), ("Users/Ana/Downloads/Win11_23H2_x64.iso", 6.2, 700),
          ("Users/Ana/Documents/Recordings/Team_call_2025-03-14.mp4", 3.6, 210),
          ("Users/Ana/Videos/2025/Wedding/RAW/Speeches_cam2.mp4", 6.1, 240)],
    "D": [("Backups/Backup_2025-08.zip", 9.4, 370), ("Media/GoPro/GoPro_Ride_Merged.mp4", 7.9, 150),
          ("Media/Courses/Lecture_series_ep12.mkv", 2.4, 380), ("Archive/photos_raw_2024.7z", 2.2, 330)],
    "E": [("Games/StarRunner/Content/content_04.pak", 4.8, 1)],
    "Z": [("Movies/Family/Summer_2023_full.mp4", 14.2, 500), ("Movies/Family/Birthday_raw.mov", 8.8, 420),
          ("Backups/laptop_image.vhdx", 31.5, 200)],
}
DRIVES = {"C": ("Windows", "NVMe SSD", 953, 812), "D": ("Media", "HDD", 1863, 1239), "E": ("Games", "SSD", 931, 671),
          "Z": ("Family", "Network share", 3726, 2950)}


def fail(msg):
    print(f"::error::{msg}")
    sys.stdout.flush()
    os._exit(1)


def make_big(path, gb, age_days):
    sparse.make(path, int(gb * GB), time.time() - age_days * 86400)


def build():
    drives = []
    for letter, files in SAMPLE.items():
        root = os.path.join(TMP, letter) + os.sep
        for rel, size, age in files:
            make_big(os.path.join(root, *rel.split("/")), size, age)
        for i in range(30):  # some ordinary small files
            small = os.path.join(root, "Users", "Ana", "Documents", f"note_{i}.txt")
            os.makedirs(os.path.dirname(small), exist_ok=True)
            with open(small, "w") as f:
                f.write("x" * 100)
        label, media, total, used = DRIVES[letter]
        drives.append(dict(root=root, letter=letter, label=label, media=media, total=total * GB, used=used * GB,
                           free=(total - used) * GB, network=letter == "Z", online=True,
                           unc="\\\\NAS\\Family" if letter == "Z" else ""))
    return drives


def shot(win, name):
    if SHOTS:
        os.makedirs(SHOTS, exist_ok=True)
        win.grab().save(os.path.join(SHOTS, f"{name}.png"))
        print(f"  screenshot {name}.png")


def main():
    free_before = shutil.disk_usage(TMP).free
    drives = build()
    used = free_before - shutil.disk_usage(TMP).free
    if used > 2 * GB:
        fail(f"sample files used {used / GB:.1f} GB of real disk space; they should be sparse")
    ds.list_drives = lambda include_usb=False, shares=(), include_network=True: drives
    q = app.create_app()
    state = app.State(ds.Settings(os.path.join(TMP, "settings.json")))
    state.load()

    # the real scanner, on the sample drives
    for d in drives:
        res = ds.scan_drive(d["root"])
        if res["stopped"]:
            fail("scan stopped by itself")
        state.scan[d["root"]] = res
    found = {f["name"] for r in state.scan.values() for f in r["large"]}
    if "Ubuntu-dev.vhdx" not in found or "note_1.txt" in found:
        fail(f"scanner found the wrong files: {sorted(found)}")
    # sample group totals so the treemap looks like a real C: drive
    state.scan[drives[0]["root"]]["groups"].update(
        {"video": 288 * GB, "vm": 164 * GB, "game": 121 * GB, "windows": 64 * GB, "zip": 96 * GB, "temp": 8.6 * GB})
    state.scan[drives[0]["root"]]["files"] = 1_180_000
    hib = next(f for f in state.large_files() if f["name"] == "hiberfil.sys")
    if not hib["locked"]:
        fail("hiberfil.sys should be locked")
    state.temp = {"upd": (3.4 * GB, 1840), "usr": (2.7 * GB, 21480), "win": (1.9 * GB, 6310),
                  "web": (1.8 * GB, 38200), "del": (1.6 * GB, 412), "dmp": (0.9 * GB, 96),
                  "thb": (0.4 * GB, 22), "bin": (0.5 * GB, 143)}
    state.temp_at = time.time()
    state.settings["temp_history"] = {time.strftime("%Y-%m"): int(12 * GB)}

    win = app.MainWindow(state)
    win.resize(1440, 900)
    win.show()
    for key in ("overview", "large", "temp", "settings"):
        win.go(key)
        QTest.qWait(1800)
        shot(win, key)

    lf = win.pages["large"]
    wedding = next(f["path"] for f in state.large_files() if f["name"].startswith("Wedding"))
    lf.select(wedding)
    for f in state.large_files():
        if f["name"] in ("Ubuntu-dev.vhdx", "Wedding_ceremony_4K.mov", "Win11_23H2_x64.iso"):
            lf.checked.add(f["path"])
    win.go("large")
    QTest.qWait(1500)
    shot(win, "large_selected")

    state.queue = [f["path"] for f in state.large_files() if f["kind"] == "video"][:3]
    win.go("shrink")
    QTest.qWait(2200)
    shot(win, "shrink")

    # scan screen, mid-scan (drives a fake progress so the screenshot doesn't depend on timing)
    sp = win.pages["scan"]
    win.go("scan")
    sp.roots = [d["root"] for d in drives]
    sp.used_total = sum(d["used"] for d in drives)
    sp.started = time.monotonic() - 30
    sp.drive_index = 0
    sp.found = []
    sp.set_running(True)
    sp._title_for(0)
    for i, f in enumerate(state.large_files()[:3]):
        sp.on_progress(dict(drive=0, files=1_180_000, bytes=int(0.64 * sp.used_total), folder=os.path.dirname(f["path"]),
                            found=i + 1, rate=58400.0, large=[f]))
        sp.spark.push(52000 + i * 3000)
    for v in (40000, 52000, 57000, 55000, 59000, 58400, 60000, 57000, 58400):
        sp.spark.push(v)
    QTest.qWait(1200)
    shot(win, "scan")
    sp.set_running(False)

    # safety checks on the real removal code
    if ds.check_removable(hib["path"]) is None:
        fail("check_removable allowed hiberfil.sys")
    try:
        ds.send_to_recycle_bin([hib["path"]])
        fail("send_to_recycle_bin accepted a system file")
    except PermissionError:
        pass
    if not os.path.exists(hib["path"]):
        fail("a protected file disappeared")

    # Review drive: open a folder, mark some Keep / Delete
    rv = win.pages["review"]
    win.go("review")
    rv.pick_drive(drives[0]["root"])
    QTest.qWait(600)
    ana = os.path.join(drives[0]["root"], "Users", "Ana")
    rv.items = []
    rv.open_folder(ana)
    for _ in range(100):  # the folder is read on a background thread
        QTest.qWait(100)
        if rv.items and not rv.loading:
            break
    names = sorted(i["name"] for i in rv.items)
    if names != ["Documents", "Downloads", "VMs", "Videos"]:
        import faulthandler
        faulthandler.dump_traceback(sys.stdout, all_threads=True)
        t0 = time.monotonic()
        direct = app.list_folder(ana, state.scan[drives[0]["root"]].get("dirs", {}))
        print("direct list_folder:", sorted(i["name"] for i in direct), f"{time.monotonic() - t0:.2f}s")
        sys.stdout.flush()
        fail(f"Review listed {names} for {rv.folder!r} (loading={rv.loading}, "
             f"error={getattr(rv, 'list_error', '')!r})")
    for it in rv.items:
        if it["name"] == "VMs":
            rv.set_choice(it, "delete")
        if it["name"] == "Videos":
            rv.set_choice(it, "keep")
    rv.on_listed(rv.folder, rv.items)
    QTest.qWait(1500)
    shot(win, "review")
    if "VMs" not in {c["name"] for c in rv._effective_deletes().values()}:
        fail("review choices not recorded")
    rv.choices = {}
    # network drive shows on the Overview and its files are flagged as network
    win.go("overview")
    QTest.qWait(1500)
    shot(win, "overview_network")
    z = next(f for f in state.large_files() if f["name"] == "laptop_image.vhdx")
    if not state.is_network(z["path"]):
        fail("network file not recognised")
    win.go("settings")
    QTest.qWait(800)
    shot(win, "settings_network")
    # Keep: a kept file is no longer suggested
    state.keep([z["path"]])
    if any(f["path"] == z["path"] for f in state.over_threshold()):
        fail("kept file still suggested")
    state.unkeep([z["path"]])

    win.close()
    q.processEvents()
    shutil.rmtree(TMP, ignore_errors=True)
    print("GUI smoke test passed")


if __name__ == "__main__":
    main()
