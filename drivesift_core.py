"""DriveSift engine: drive listing, low-priority scanning, temp cleanup and safe deleting.

Nothing in here talks to the internet. Everything that removes a file goes through
`check_removable()` first, which refuses Windows system files, protected folders and
anything reached through a link or junction.
"""
import ctypes
import fnmatch
import glob
import json
import os
import shutil
import subprocess
import sys
import threading
import time

APP_NAME = "DriveSift"
VERSION = "0.2.0"
IS_WIN = os.name == "nt"
GB = 1024 ** 3
MIN_TRACKED = 1 * GB  # smallest "large file" the index keeps (the limit can go down to 1 GB)
FILE_ATTRIBUTE_REPARSE_POINT = 0x400
FILE_ATTRIBUTE_SYSTEM = 0x4
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

# ----------------------------------------------------------------------------
# Files on disk that belong to DriveSift
# ----------------------------------------------------------------------------


def data_dir():
    base = os.environ.get("LOCALAPPDATA") or os.path.join(os.path.expanduser("~"), ".local", "share")
    path = os.path.join(base, APP_NAME)
    os.makedirs(path, exist_ok=True)
    return path


def app_dir():
    if getattr(sys, "frozen", False):
        return os.path.dirname(sys.executable)
    return os.path.dirname(os.path.abspath(__file__))


def resource_path(*parts):
    for base in (getattr(sys, "_MEIPASS", None), app_dir()):
        if base:
            p = os.path.join(base, *parts)
            if os.path.exists(p):
                return p
    return None


DEFAULTS = {
    "threshold_gb": 2,
    "drives": None,            # None = every local fixed drive (network drives only when ticked)
    "include_usb": False,
    "shares": [],              # \\\\server\\share addresses added by the person
    "kept": [],                # paths marked Keep: never suggested again
    "excluded": [],
    "delete_mode": "recycle",  # "recycle" or "ask_permanent"
    "keep_log": True,
    "low_priority": True,
    "pause_busy": True,
    "pause_battery": True,
    "budget": "balanced",
    "codec": "h265",
    "shrink_percent": 40,
    "replace_original": True,
    "temp_min_age_days": 2,
    "temp_unchecked": ["bin"],
    "temp_history": {},        # "YYYY-MM" -> bytes freed
}


class Settings(dict):
    """Settings saved as JSON in %LOCALAPPDATA%\\DriveSift\\settings.json."""

    def __init__(self, path=None):
        super().__init__(DEFAULTS)
        self.path = path or os.path.join(data_dir(), "settings.json")
        try:
            with open(self.path, encoding="utf-8") as f:
                saved = json.load(f)
            if isinstance(saved, dict):
                self.update({k: v for k, v in saved.items() if k in DEFAULTS})
        except (OSError, ValueError):
            pass

    def save(self):
        tmp = self.path + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(dict(self), f, indent=1)
            os.replace(tmp, self.path)
        except OSError:
            pass

    def set(self, key, value):
        self[key] = value
        self.save()


def log_removal(action, path, size):
    try:
        with open(os.path.join(data_dir(), "removed.log"), "a", encoding="utf-8") as f:
            f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')}\t{action}\t{size}\t{path}\n")
    except OSError:
        pass


# ----------------------------------------------------------------------------
# Formatting
# ----------------------------------------------------------------------------

def gb(n, digits=1):
    return f"{n / GB:.{digits}f}"


def fmt_size(n):
    if n >= 1024 * GB:
        return f"{n / (1024 * GB):.2f} TB"
    if n >= GB:
        return f"{n / GB:.1f} GB"
    if n >= 1024 ** 2:
        return f"{n / 1024 ** 2:.0f} MB"
    return f"{n / 1024:.0f} KB"


def fmt_ago(ts, now=None):
    if not ts:
        return "—"
    d = max(0, (now or time.time()) - ts)
    for limit, unit, div in ((3600, "minute", 60), (86400, "hour", 3600), (86400 * 30, "day", 86400),
                             (86400 * 365, "month", 86400 * 30), (float("inf"), "year", 86400 * 365)):
        if d < limit:
            n = max(1, int(d // div))
            if unit == "day" and n == 1:
                return "yesterday"
            return f"{n} {unit}{'s' if n != 1 else ''} ago"
    return "—"


def fmt_count(n):
    if n >= 1_000_000:
        return f"{n / 1_000_000:.2f} M"
    if n >= 10_000:
        return f"{n / 1000:.0f} K"
    return f"{n:,}"


# ----------------------------------------------------------------------------
# File types
# ----------------------------------------------------------------------------

VIDEO_EXTS = {".mp4", ".mov", ".mkv", ".avi", ".wmv", ".m4v", ".webm", ".flv", ".mts", ".m2ts",
              ".ts", ".mpg", ".mpeg", ".3gp", ".vob", ".mxf"}
VM_EXTS = {".vhd", ".vhdx", ".avhdx", ".vmdk", ".vdi", ".qcow2", ".vmem", ".vmsn", ".hdd"}
IMAGE_EXTS = {".iso", ".img", ".wim", ".esd", ".dmg", ".bin"}
ARCHIVE_EXTS = {".zip", ".7z", ".rar", ".tar", ".gz", ".tgz", ".bz2", ".xz", ".zst", ".cab", ".bak"}
GAME_EXTS = {".pak", ".ucas", ".utoc", ".vpk", ".bsa", ".ba2", ".forge", ".assets", ".bundle", ".rpf",
             ".arc", ".dat", ".big", ".wad", ".gcf"}
SYSTEM_FILES = {"pagefile.sys", "hiberfil.sys", "swapfile.sys", "memory.dmp", "dumpstack.log"}

# kind -> (label shown to people, chart colour, darker tile colour)
KINDS = {
    "video": ("Video", "#22D3EE", "#155E75"),
    "vm": ("Virtual disk", "#8C7BFF", "#3B2F8F"),
    "iso": ("Disk image", "#C3BCFF", "#4A3F8F"),
    "zip": ("Archive", "#FBBF24", "#7A5A12"),
    "game": ("Game data", "#F0459B", "#7A1F52"),
    "sys": ("Windows system file", "#5B6190", "#2A2F5E"),
    "other": ("Other", "#5B6190", "#262B52"),
}
# treemap groups -> label
GROUPS = {"video": "Videos", "vm": "Virtual machines", "game": "Games", "zip": "Archives",
          "iso": "Disk images", "windows": "Windows", "apps": "Apps", "temp": "Temp", "other": "Other"}
GROUP_TILES = {"video": "#155E75", "vm": "#3B2F8F", "game": "#7A1F52", "zip": "#7A5A12",
               "iso": "#4A3F8F", "windows": "#2A2F5E", "apps": "#24485A", "temp": "#14533F", "other": "#1F2347"}


def file_kind(name, path_lower=""):
    n = name.lower()
    if n in SYSTEM_FILES:
        return "sys"
    ext = os.path.splitext(n)[1]
    if ext in VIDEO_EXTS:
        return "video"
    if ext in VM_EXTS:
        return "vm"
    if ext in IMAGE_EXTS:
        return "iso"
    if ext in ARCHIVE_EXTS:
        return "zip"
    if ext in GAME_EXTS or "\\games\\" in path_lower or "steamapps" in path_lower:
        return "game"
    return "other"


# ----------------------------------------------------------------------------
# Windows helpers (all of them do nothing harmful when they fail)
# ----------------------------------------------------------------------------

def is_admin():
    if not IS_WIN:
        return hasattr(os, "geteuid") and os.geteuid() == 0
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except (OSError, AttributeError):
        return False


def background_mode(on):
    """Lower (or restore) this thread's CPU *and* disk priority, so a scan never makes the PC feel slow."""
    if not IS_WIN:
        return
    try:
        k = ctypes.windll.kernel32
        k.SetThreadPriority(k.GetCurrentThread(), 0x00010000 if on else 0x00020000)
    except (OSError, AttributeError):
        pass


def on_battery():
    if not IS_WIN:
        return False

    class SPS(ctypes.Structure):
        _fields_ = [("ACLineStatus", ctypes.c_ubyte), ("BatteryFlag", ctypes.c_ubyte),
                    ("BatteryLifePercent", ctypes.c_ubyte), ("SystemStatusFlag", ctypes.c_ubyte),
                    ("BatteryLifeTime", ctypes.c_ulong), ("BatteryFullLifeTime", ctypes.c_ulong)]
    s = SPS()
    try:
        if ctypes.windll.kernel32.GetSystemPowerStatus(ctypes.byref(s)):
            return s.ACLineStatus == 0
    except (OSError, AttributeError):
        pass
    return False


def user_is_busy():
    """True while a game, full-screen app or presentation is running."""
    if not IS_WIN:
        return False
    state = ctypes.c_int(0)
    try:
        if ctypes.windll.shell32.SHQueryUserNotificationState(ctypes.byref(state)) == 0:
            return state.value in (2, 3, 4)  # BUSY, RUNNING_D3D_FULL_SCREEN, PRESENTATION_MODE
    except (OSError, AttributeError):
        pass
    return False


class ProcessMeter:
    """CPU % and memory of this app (for the eco card). Cheap: two system calls."""

    def __init__(self):
        self.last = None

    def sample(self):
        if not IS_WIN:
            return 0.0, 0
        try:
            from ctypes import wintypes
            k = ctypes.windll.kernel32
            k.GetCurrentProcess.restype = wintypes.HANDLE  # a pseudo-handle (-1): keep all 64 bits
            h = wintypes.HANDLE(k.GetCurrentProcess())
            c, e, kt, ut = (ctypes.c_ulonglong() for _ in range(4))
            k.GetProcessTimes(h, ctypes.byref(c), ctypes.byref(e), ctypes.byref(kt), ctypes.byref(ut))
            busy = (kt.value + ut.value) / 1e7
            now = time.monotonic()
            cpu = 0.0
            if self.last:
                cpu = 100.0 * (busy - self.last[0]) / max(now - self.last[1], 1e-3) / (os.cpu_count() or 1)
            self.last = (busy, now)

            class PMC(ctypes.Structure):
                _fields_ = [("cb", ctypes.c_ulong), ("PageFaultCount", ctypes.c_ulong)] + [
                    (n, ctypes.c_size_t) for n in ("PeakWorkingSetSize", "WorkingSetSize",
                                                   "QuotaPeakPagedPoolUsage", "QuotaPagedPoolUsage",
                                                   "QuotaPeakNonPagedPoolUsage", "QuotaNonPagedPoolUsage",
                                                   "PagefileUsage", "PeakPagefileUsage", "PrivateUsage")]
            pmc = PMC()
            pmc.cb = ctypes.sizeof(PMC)
            ctypes.windll.psapi.GetProcessMemoryInfo(h, ctypes.byref(pmc), pmc.cb)
            return max(cpu, 0.0), pmc.PrivateUsage
        except (OSError, AttributeError):
            return 0.0, 0


# ----------------------------------------------------------------------------
# Drives
# ----------------------------------------------------------------------------

def _media_type(letter):
    """'NVMe SSD', 'SSD', 'HDD' or 'Drive'. Opening the volume with no access rights needs no admin."""
    if not IS_WIN:
        return "Drive"
    from ctypes import wintypes
    k = ctypes.windll.kernel32
    k.CreateFileW.restype = wintypes.HANDLE
    h = k.CreateFileW(f"\\\\.\\{letter}:", 0, 3, None, 3, 0, None)
    if not h or h == wintypes.HANDLE(-1).value:
        return "Drive"
    try:
        IOCTL_STORAGE_QUERY_PROPERTY = 0x2D1400
        ret = wintypes.DWORD()

        def query(prop_id, size):
            q = (ctypes.c_ulong * 3)(prop_id, 0, 0)  # PropertyId, PropertyStandardQuery
            out = ctypes.create_string_buffer(size)
            ok = k.DeviceIoControl(wintypes.HANDLE(h), IOCTL_STORAGE_QUERY_PROPERTY, q, ctypes.sizeof(q),
                                   out, size, ctypes.byref(ret), None)
            return out.raw if ok else None

        seek = query(7, 12)  # StorageDeviceSeekPenaltyProperty -> DEVICE_SEEK_PENALTY_DESCRIPTOR
        dev = query(0, 1024)  # StorageDeviceProperty -> STORAGE_DEVICE_DESCRIPTOR
        bus = int.from_bytes(dev[28:32], "little") if dev and len(dev) >= 32 else 0
        if bus == 17:
            return "NVMe SSD"
        if seek is not None:
            incurs = seek[8]
            if bus == 7:
                return "USB drive"
            return "HDD" if incurs else "SSD"
        return "USB drive" if bus == 7 else "Drive"
    except (OSError, AttributeError):
        return "Drive"
    finally:
        k.CloseHandle(wintypes.HANDLE(h))


def _mapped_unc(letter):
    """'\\\\NAS\\Media' for a mapped network drive letter, else ''."""
    if not IS_WIN:
        return ""
    buf = ctypes.create_unicode_buffer(1024)
    size = ctypes.c_ulong(1024)
    try:
        if ctypes.windll.mpr.WNetGetConnectionW(f"{letter}:", buf, ctypes.byref(size)) == 0:
            return buf.value
    except (OSError, AttributeError):
        pass
    return ""


def is_unc(path):
    return path.startswith("\\\\") or path.startswith("//")


def share_name(unc):
    parts = [p for p in unc.replace("/", "\\").split("\\") if p]
    return "\\\\" + "\\".join(parts[:2]) if len(parts) >= 2 else unc


def valid_share(text):
    """True for \\\\server\\share (optionally with a sub-folder)."""
    t = text.strip().replace("/", "\\")
    parts = [p for p in t.split("\\") if p]
    return t.startswith("\\\\") and len(parts) >= 2 and not any(c in t for c in '<>"|?*')


def is_network_path(path, drives=None):
    """True for files on a network share (UNC path or a mapped network drive letter)."""
    up = path.upper()
    for d in sorted(drives or [], key=lambda d: -len(d["root"])):  # DriveSift's own drive list first
        if up.startswith(d["root"].upper()):
            return bool(d.get("network"))
    if is_unc(path):
        return True
    if IS_WIN and len(path) >= 2 and path[1] == ":":
        try:
            return ctypes.windll.kernel32.GetDriveTypeW(path[:2] + "\\") == 4  # DRIVE_REMOTE
        except (OSError, AttributeError):
            return False
    return False


def _share_drive(unc):
    unc = unc.rstrip("\\/") + "\\"
    d = dict(root=unc, letter="", label=share_name(unc), media="Network share", network=True, unc=share_name(unc),
             total=0, used=0, free=0, online=False)
    try:
        u = shutil.disk_usage(unc)
        d.update(total=u.total, used=u.used, free=u.free, online=True)
    except OSError:
        pass
    return d


def drive_name(d):
    """'C: Windows', 'Z: Media' or '\\\\NAS\\Media'."""
    if d.get("letter") and d["letter"] != "/":
        return f"{d['letter']}: {d['label']}"
    return d["label"]


def list_drives(include_usb=False, shares=(), include_network=True):
    """[{root, letter, label, media, total, used, free, network, online}] for local fixed drives,
    optionally USB drives, mapped network drives and saved network shares."""
    drives = []
    if IS_WIN:
        k = ctypes.windll.kernel32
        mask = k.GetLogicalDrives()
        for i in range(26):
            if not mask & (1 << i):
                continue
            letter = chr(65 + i)
            root = f"{letter}:\\"
            kind = k.GetDriveTypeW(root)
            if kind == 4 and include_network:  # a mapped network drive
                unc = _mapped_unc(letter)
                d = _share_drive(root)
                d.update(letter=letter, unc=unc, label=(unc.rstrip("\\").split("\\")[-1] if unc else "Network"))
                drives.append(d)
                continue
            if kind != 3 and not (include_usb and kind == 2):  # 3 = fixed, 2 = removable
                continue
            name = ctypes.create_unicode_buffer(261)
            k.GetVolumeInformationW(root, name, 261, None, None, None, None, 0)
            try:
                u = shutil.disk_usage(root)
            except OSError:
                continue
            label = name.value or ("Windows" if os.environ.get("SystemDrive", "C:")[0] == letter else "Local Disk")
            drives.append(dict(root=root, letter=letter, label=label, media=_media_type(letter),
                               total=u.total, used=u.used, free=u.free, network=False, online=True))
    else:  # used by the tests on Linux
        u = shutil.disk_usage("/")
        drives.append(dict(root="/", letter="/", label="Root", media="Drive",
                           total=u.total, used=u.used, free=u.free, network=False, online=True))
    if include_network:
        mapped = {os.path.normcase(d.get("unc", "")) for d in drives if d.get("network")}
        for unc in shares:
            if os.path.normcase(share_name(unc)) not in mapped:
                drives.append(_share_drive(unc))
    return drives


# ----------------------------------------------------------------------------
# Protection rules
# ----------------------------------------------------------------------------

def _norm(p):
    return os.path.normcase(os.path.abspath(p)).rstrip("\\/")


_PROTECTED = {}


def protected_roots():
    """Windows, Program Files and ProgramData (as written and fully resolved). Worked out once."""
    env = os.environ
    key = tuple(env.get(k, "") for k in ("SystemRoot", "windir", "ProgramFiles", "ProgramFiles(x86)",
                                          "ProgramW6432", "ProgramData", "SystemDrive"))
    if key not in _PROTECTED:
        _PROTECTED.clear()
        _PROTECTED[key] = _protected_roots(env)
    return _PROTECTED[key]


def _protected_roots(env):
    roots = [env.get("SystemRoot") or env.get("windir"), env.get("ProgramFiles"),
             env.get("ProgramFiles(x86)"), env.get("ProgramW6432"), env.get("ProgramData")]
    if IS_WIN:
        drive = (env.get("SystemDrive") or "C:") + "\\"
        roots += [os.path.join(drive, "Windows"), os.path.join(drive, "Program Files"),
                  os.path.join(drive, "Program Files (x86)"), os.path.join(drive, "ProgramData")]
    roots = [r for r in roots if r]
    # both as written and fully resolved (links followed, short 8.3 names like RUNNER~1 expanded)
    return {_norm(r) for r in roots} | {_norm(os.path.realpath(r)) for r in roots}


def _within(path, root):
    path, root = _norm(path), _norm(root)
    return path == root or path.startswith(root + os.sep)


def check_removable(path):
    """None if DriveSift may remove this large file, else the reason it won't."""
    name = os.path.basename(path).lower()
    if name in SYSTEM_FILES:
        return "Managed by Windows."
    try:
        st = os.lstat(path)
    except OSError:
        return "The file is no longer there."
    if os.path.islink(path) or getattr(st, "st_file_attributes", 0) & FILE_ATTRIBUTE_REPARSE_POINT:
        return "It's a link to another place, not the file itself."
    if getattr(st, "st_file_attributes", 0) & FILE_ATTRIBUTE_SYSTEM:
        return "Marked as a Windows system file."
    if not os.path.isfile(path):
        return "Not a regular file."
    for root in protected_roots():
        if _within(path, root):
            return "It's inside a Windows or program folder."
    real = os.path.realpath(path)
    for root in protected_roots():
        if _within(real, root):
            return "It's inside a Windows or program folder."
    return None


def check_removable_dir(path):
    """None if DriveSift may remove this folder, else the reason it won't."""
    p = _norm(path)
    drive_root = os.path.splitdrive(os.path.abspath(path))[0]
    if not os.path.basename(p) or p == _norm(drive_root + os.sep) or (is_unc(path) and len(
            [x for x in path.replace("/", "\\").split("\\") if x]) <= 2):
        return "It's a whole drive or share."
    try:
        st = os.lstat(path)
    except OSError:
        return "The folder is no longer there."
    if os.path.islink(path) or getattr(st, "st_file_attributes", 0) & FILE_ATTRIBUTE_REPARSE_POINT:
        return "It's a link to another place, not a real folder."
    if os.path.basename(p) in SKIP_DIRS:
        return "Managed by Windows."
    home = os.path.expanduser("~")
    users = os.path.dirname(home)
    for keep in (home, users, os.path.join(home, "AppData")):
        if p == _norm(keep):
            return "It's a main Windows user folder."
    real = os.path.realpath(path)
    for root in protected_roots():
        if _within(path, root) or _within(real, root) or _within(root, path):
            return "It's (or holds) a Windows or program folder."
    return None


def check_removable_any(path):
    return check_removable_dir(path) if os.path.isdir(path) and not os.path.islink(path) else check_removable(path)


def remove_tree(top):
    """Delete a folder for good without ever following a link or junction out of it.
    Links inside are removed as links; whatever they point to is left alone. Returns (bytes, skipped)."""
    reason = check_removable_dir(top)
    if reason:
        raise PermissionError(f"{os.path.basename(top)}: {reason}")
    freed = skipped = 0
    dirs = [top]
    stack = [top]
    while stack:
        d = stack.pop()
        try:
            it = os.scandir(d)
        except OSError:
            skipped += 1
            continue
        with it:
            for e in it:
                try:
                    st = e.stat(follow_symlinks=False)
                    link = e.is_symlink() or getattr(st, "st_file_attributes", 0) & FILE_ATTRIBUTE_REPARSE_POINT
                    if link:  # remove the link/junction itself; what it points to is left alone
                        try:
                            os.rmdir(e.path)  # junctions and directory links
                        except OSError:
                            os.remove(e.path)  # file links
                    elif e.is_dir(follow_symlinks=False):
                        dirs.append(e.path)
                        stack.append(e.path)
                    else:
                        os.remove(e.path)
                        freed += st.st_size
                except OSError:
                    skipped += 1
    for d in reversed(dirs):
        try:
            os.rmdir(d)
        except OSError:
            skipped += 1
    return freed, skipped


SYSTEM_HINTS = {
    "hiberfil.sys": "Used for hibernation and Fast Startup. It goes away if hibernation is turned off "
                    "(admin command: powercfg /h off).",
    "pagefile.sys": "Windows' virtual memory. Its size is set in System > About > Advanced system settings "
                    "> Performance > Advanced.",
    "swapfile.sys": "Used by Store apps. Windows manages its size.",
}


# ----------------------------------------------------------------------------
# Removing files
# ----------------------------------------------------------------------------

def send_to_recycle_bin(paths):
    """Move files to the Recycle Bin. Windows asks first if a file is too big for the bin.
    Returns the list of paths that are gone afterwards."""
    for p in paths:
        reason = check_removable_any(p)
        if reason:
            raise PermissionError(f"{os.path.basename(p)}: {reason}")
    if not paths:
        return []
    if not IS_WIN:
        raise OSError("The Recycle Bin is only available on Windows")
    from ctypes import wintypes

    class SHFILEOPSTRUCTW(ctypes.Structure):
        _fields_ = [("hwnd", wintypes.HWND), ("wFunc", wintypes.UINT), ("pFrom", wintypes.LPCWSTR),
                    ("pTo", wintypes.LPCWSTR), ("fFlags", ctypes.c_ushort), ("fAnyOperationsAborted", wintypes.BOOL),
                    ("hNameMappings", ctypes.c_void_p), ("lpszProgressTitle", wintypes.LPCWSTR)]
    FO_DELETE, FOF_SILENT, FOF_NOCONFIRMATION, FOF_ALLOWUNDO, FOF_NOERRORUI, FOF_WANTNUKEWARNING = \
        3, 0x4, 0x10, 0x40, 0x400, 0x4000
    op = SHFILEOPSTRUCTW()
    op.wFunc = FO_DELETE
    op.pFrom = "\0".join(os.path.abspath(p) for p in paths) + "\0\0"
    # FOF_WANTNUKEWARNING: if a file can't go to the bin, Windows asks before deleting it for good
    op.fFlags = FOF_ALLOWUNDO | FOF_NOCONFIRMATION | FOF_SILENT | FOF_NOERRORUI | FOF_WANTNUKEWARNING
    ctypes.windll.shell32.SHFileOperationW(ctypes.byref(op))
    return [p for p in paths if not os.path.exists(p)]


def delete_permanently(path):
    """Delete a file or folder for good (after the window has asked). Returns bytes freed."""
    if os.path.isdir(path) and not os.path.islink(path):
        return remove_tree(path)[0]
    reason = check_removable(path)
    if reason:
        raise PermissionError(f"{os.path.basename(path)}: {reason}")
    size = os.path.getsize(path)
    os.remove(path)
    return size


def show_in_explorer(path):
    if IS_WIN:
        subprocess.Popen(["explorer", "/select,", os.path.normpath(path)], creationflags=NO_WINDOW)


# ----------------------------------------------------------------------------
# Scanning
# ----------------------------------------------------------------------------

SKIP_DIRS = {"$recycle.bin", "system volume information", "$windows.~bt", "$windows.~ws", "config.msi"}


class ScanControl:
    """Lets the window pause or stop a running scan."""

    def __init__(self):
        self.stop = False
        self.run = threading.Event()
        self.run.set()

    def wait(self):
        self.run.wait()
        return not self.stop


def _group(path_lower, kind, win_root, apps, temps):
    if path_lower.startswith(win_root):
        return "windows"
    if any(path_lower.startswith(t) for t in temps):
        return "temp"
    if any(path_lower.startswith(a) for a in apps):
        return "apps" if kind in ("other", "sys") else kind
    return kind if kind in GROUPS else "other"


DIR_TRACKED = 32 * 1024 ** 2  # folders this big or bigger keep their total (for Review drive)


def scan_drive(root, excluded=(), control=None, progress=None, low_priority=True):
    """Walk one drive without following links or junctions.

    Keeps only files of MIN_TRACKED or more, a byte total per file group, and the total of every
    folder of DIR_TRACKED or more, so memory stays small however many files the drive has.
    `progress(dict)` is called about ten times a second.
    """
    control = control or ScanControl()
    excluded = [_norm(e) for e in excluded]
    win_root = _norm(os.environ.get("SystemRoot") or "C:\\Windows") + os.sep
    apps = [_norm(r) + os.sep for r in protected_roots() if not r.endswith("windows")]
    temps = [_norm(p) + os.sep for p in (os.environ.get("TEMP"), os.environ.get("TMP")) if p]
    groups = {}
    large = []
    own = {}  # folder -> bytes of the files directly in it
    files = bytes_seen = 0
    last = time.monotonic()
    rate_t, rate_n = last, 0
    rate = 0.0
    stack = [root]
    if low_priority:
        background_mode(True)
    try:
        while stack:
            if not control.wait():
                break
            folder = stack.pop()
            if any(_within(folder, e) for e in excluded):
                continue
            try:
                it = os.scandir(folder)
            except OSError:
                continue
            here = 0
            with it:
                for entry in it:
                    try:
                        if entry.is_symlink():
                            continue
                        if entry.is_dir(follow_symlinks=False):
                            st = entry.stat(follow_symlinks=False)
                            if getattr(st, "st_file_attributes", 0) & FILE_ATTRIBUTE_REPARSE_POINT:
                                continue  # junctions and mount points: counted where they really live
                            if entry.name.lower() not in SKIP_DIRS:
                                stack.append(entry.path)
                            continue
                        st = entry.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    size = st.st_size
                    files += 1
                    here += size
                    bytes_seen += size
                    pl = entry.path.lower()
                    kind = file_kind(entry.name, pl)
                    g = _group(pl, kind, win_root, apps, temps)
                    groups[g] = groups.get(g, 0) + size
                    if size >= MIN_TRACKED:
                        large.append(dict(path=entry.path, name=entry.name, size=size,
                                          mtime=st.st_mtime, kind=kind))
            own[folder] = here
            now = time.monotonic()
            if progress and now - last >= 0.1:
                if now - rate_t >= 1.0:
                    rate = (files - rate_n) / (now - rate_t)
                    rate_t, rate_n = now, files
                last = now
                progress(dict(files=files, bytes=bytes_seen, folder=folder, found=len(large), rate=rate,
                              large=large[-3:]))
    finally:
        if low_priority:
            background_mode(False)
    large.sort(key=lambda f: -f["size"])
    return dict(root=root, files=files, bytes=bytes_seen, groups=groups, large=large,
                dirs=folder_totals(own, root), stopped=control.stop, when=time.time())


def folder_totals(own, root):
    """Add each folder's own bytes into every parent up to root; keep folders of DIR_TRACKED or more.
    Keys are os.path.normpath() paths, so 'C:\\' and '\\\\NAS\\Media\\' keep their trailing separator."""
    total = {}
    for p, v in own.items():
        k = os.path.normpath(p)
        total[k] = total.get(k, 0) + v
    rootk = os.path.normpath(root)
    for path in sorted(total, key=lambda p: -p.count(os.sep)):  # deepest first
        if path == rootk:
            continue
        parent = os.path.dirname(path)
        if parent and parent != path:
            total[parent] = total.get(parent, 0) + total[path]
    return {p: v for p, v in total.items() if v >= DIR_TRACKED}


def save_scan(results, path=None):
    path = path or os.path.join(data_dir(), "last_scan.json")
    try:
        with open(path + ".tmp", "w", encoding="utf-8") as f:
            json.dump(results, f)
        os.replace(path + ".tmp", path)
    except OSError:
        pass


def load_scan(path=None):
    path = path or os.path.join(data_dir(), "last_scan.json")
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


# ----------------------------------------------------------------------------
# Temp & cache cleanup
# ----------------------------------------------------------------------------

def _env(name, fallback=""):
    return os.environ.get(name) or fallback


def _browser_caches():
    la = _env("LOCALAPPDATA")
    pats = []
    for vendor in (("Microsoft", "Edge"), ("Google", "Chrome"), ("BraveSoftware", "Brave-Browser")):
        base = os.path.join(la, *vendor, "User Data", "*")
        # only cache folders: never cookies, history, passwords or settings
        pats += [os.path.join(base, "Cache", "Cache_Data"), os.path.join(base, "Code Cache"),
                 os.path.join(base, "GPUCache")]
    pats.append(os.path.join(la, "Mozilla", "Firefox", "Profiles", "*", "cache2"))
    return pats


def temp_categories():
    """Each category: key, name, display path, tag, folders (globs), optional file pattern."""
    sysroot = _env("SystemRoot", "C:\\Windows")
    la = _env("LOCALAPPDATA")
    pd = _env("ProgramData", "C:\\ProgramData")
    return [
        dict(key="upd", name="Windows Update leftovers", show=os.path.join(sysroot, "SoftwareDistribution", "Download"),
             tag="Safe", admin=True, color="#22D3EE",
             dirs=[os.path.join(sysroot, "SoftwareDistribution", "Download")]),
        dict(key="usr", name="Your temp folder", show="%LOCALAPPDATA%\\Temp", tag="Safe", admin=False,
             color="#8C7BFF", dirs=[_env("TEMP") or os.path.join(la, "Temp")]),
        dict(key="win", name="Windows temp", show=os.path.join(sysroot, "Temp"), tag="Safe", admin=True,
             color="#F0459B", dirs=[os.path.join(sysroot, "Temp")]),
        dict(key="web", name="Browser caches", show="Edge · Chrome · Brave · Firefox", tag="Close browsers",
             admin=False, color="#FBBF24", dirs=_browser_caches()),
        dict(key="del", name="Delivery Optimization cache", show="…\\DeliveryOptimization\\Cache", tag="Safe",
             admin=True, color="#34D399",
             dirs=[os.path.join(sysroot, "ServiceProfiles", "NetworkService", "AppData", "Local", "Microsoft",
                                "Windows", "DeliveryOptimization", "Cache")]),
        dict(key="dmp", name="Crash dumps & error reports", show=os.path.join(pd, "Microsoft", "Windows", "WER"),
             tag="Safe", admin=False, color="#C3BCFF",
             dirs=[os.path.join(pd, "Microsoft", "Windows", "WER", "ReportArchive"),
                   os.path.join(pd, "Microsoft", "Windows", "WER", "ReportQueue"),
                   os.path.join(la, "CrashDumps"),
                   os.path.join(la, "Microsoft", "Windows", "WER", "ReportArchive")]),
        dict(key="thb", name="Thumbnail cache", show="%LOCALAPPDATA%\\Microsoft\\Windows\\Explorer",
             tag="Rebuilds", admin=False, color="#67E8F9",
             dirs=[os.path.join(la, "Microsoft", "Windows", "Explorer")], pattern="thumbcache_*.db"),
        dict(key="bin", name="Recycle Bin", show="All drives", tag="Permanent", admin=False, color="#FB7185",
             dirs=[], recycle=True),
    ]


def _expand(dirs):
    out = []
    for d in dirs:
        if not d:
            continue
        for p in (glob.glob(d) if any(c in d for c in "*?[") else [d]):
            if os.path.isdir(p) and not os.path.islink(p):
                out.append(p)
    return out


def _walk_files(top, pattern=None, recursive=True):
    """Yield (path, lstat) for files under top, never leaving it through a link or junction."""
    stack = [top]
    while stack:
        d = stack.pop()
        try:
            it = os.scandir(d)
        except OSError:
            continue
        with it:
            for e in it:
                try:
                    if e.is_symlink():
                        continue
                    st = e.stat(follow_symlinks=False)
                    if getattr(st, "st_file_attributes", 0) & FILE_ATTRIBUTE_REPARSE_POINT:
                        continue
                    if e.is_dir(follow_symlinks=False):
                        if recursive:
                            stack.append(e.path)
                    elif not pattern or fnmatch.fnmatch(e.name.lower(), pattern):
                        yield e.path, st
                except OSError:
                    continue


def recycle_bin_size():
    if not IS_WIN:
        return 0, 0

    class SHQUERYRBINFO(ctypes.Structure):
        _fields_ = [("cbSize", ctypes.c_ulong), ("i64Size", ctypes.c_longlong), ("i64NumItems", ctypes.c_longlong)]
    info = SHQUERYRBINFO()
    info.cbSize = ctypes.sizeof(info)
    try:
        if ctypes.windll.shell32.SHQueryRecycleBinW(None, ctypes.byref(info)) == 0:
            return info.i64Size, info.i64NumItems
    except (OSError, AttributeError):
        pass
    return 0, 0


def measure_temp(cat, min_age_days=2, now=None):
    """(bytes, file_count) that cleaning this category would remove."""
    if cat.get("recycle"):
        return recycle_bin_size()
    cutoff = (now or time.time()) - min_age_days * 86400
    total = count = 0
    for top in _expand(cat["dirs"]):
        for _, st in _walk_files(top, cat.get("pattern"), recursive=not cat.get("pattern")):
            if st.st_mtime <= cutoff:
                total += st.st_size
                count += 1
    return total, count


def clean_temp(cat, min_age_days=2, should_stop=lambda: False, now=None):
    """Delete this category's old files. Files in use are skipped. Returns (freed, removed, skipped)."""
    if cat.get("recycle"):
        size, n = recycle_bin_size()
        if IS_WIN and n:
            # SHERB_NOCONFIRMATION | SHERB_NOPROGRESSUI | SHERB_NOSOUND (the window already asked)
            if ctypes.windll.shell32.SHEmptyRecycleBinW(None, None, 0x7) == 0:
                return size, n, 0
        return 0, 0, n
    cutoff = (now or time.time()) - min_age_days * 86400
    freed = removed = skipped = 0
    for top in _expand(cat["dirs"]):
        top_real = os.path.realpath(top)
        for path, st in list(_walk_files(top, cat.get("pattern"), recursive=not cat.get("pattern"))):
            if should_stop():
                return freed, removed, skipped
            if st.st_mtime > cutoff:
                continue
            if not _within(os.path.realpath(path), top_real):  # belt and braces: stay inside the folder
                skipped += 1
                continue
            try:
                os.remove(path)
                freed += st.st_size
                removed += 1
            except OSError:  # in use or no permission
                skipped += 1
        if not cat.get("pattern"):
            _remove_empty_dirs(top)
    return freed, removed, skipped


def _remove_empty_dirs(top):
    """Remove now-empty sub-folders of top (never top itself, never through a link or junction)."""
    found, stack = [], [top]
    while stack:
        d = stack.pop()
        try:
            it = os.scandir(d)
        except OSError:
            continue
        with it:
            for e in it:
                try:
                    if e.is_symlink() or not e.is_dir(follow_symlinks=False):
                        continue
                    if getattr(e.stat(follow_symlinks=False), "st_file_attributes", 0) & FILE_ATTRIBUTE_REPARSE_POINT:
                        continue
                except OSError:
                    continue
                found.append(e.path)
                stack.append(e.path)
    for d in reversed(found):  # deepest first
        try:
            os.rmdir(d)  # only succeeds when empty
        except OSError:
            pass
