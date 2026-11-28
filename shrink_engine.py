"""Video shrinking for DriveSift, using the VidShrink engine (vidshrink_core.py, copied unchanged
from github.com/unknownleaves/vidshrink).

DriveSift adds a power budget on top: FFmpeg runs at a lower Windows priority and is limited to a
set number of CPU cores, so the PC stays responsive. It also pauses during games and on battery.
"""
import os
import subprocess
import threading
import time

import drivesift_core as ds
import vidshrink_core as vs

IS_WIN = os.name == "nt"
CORES = os.cpu_count() or 4
IDLE, BELOW_NORMAL, NORMAL = 0x40, 0x4000, 0x20

BUDGETS = {
    "quiet": dict(label="Background", note="2 threads, lowest priority", cores=min(2, CORES), prio=IDLE, share=0.25),
    "balanced": dict(label="Balanced", note="half the cores + GPU", cores=max(2, CORES // 2), prio=BELOW_NORMAL,
                     share=0.55),
    "full": dict(label="Full speed", note="all cores + GPU", cores=CORES, prio=NORMAL, share=0.92),
}


def find_ffmpeg():
    return vs.find_tool("ffmpeg"), vs.find_tool("ffprobe")


def _limit_process(pid, cores, prio):
    """Set the Windows priority class and CPU affinity of a running process. Silently does nothing elsewhere."""
    if not IS_WIN:
        return
    try:
        import ctypes
        k = ctypes.windll.kernel32
        h = k.OpenProcess(0x0200 | 0x0400, False, pid)  # PROCESS_SET_INFORMATION | QUERY_INFORMATION
        if not h:
            return
        try:
            k.SetPriorityClass(h, prio)
            k.SetProcessAffinityMask(h, ctypes.c_size_t((1 << max(1, min(cores, 64))) - 1))
        finally:
            k.CloseHandle(h)
    except (OSError, AttributeError):
        pass


class BudgetEncoder(vs.Encoder):
    """vidshrink_core.Encoder with a CPU budget. Only _run (which starts FFmpeg) is changed."""

    def __init__(self, ffmpeg, log, budget="balanced"):
        super().__init__(ffmpeg, log)
        self.set_budget(budget)

    def set_budget(self, budget):
        b = BUDGETS.get(budget, BUDGETS["balanced"])
        self.budget, self.cores, self.prio = budget, b["cores"], b["prio"]
        p = self.proc
        if p and p.poll() is None:
            _limit_process(p.pid, self.cores, self.prio)  # applies straight away, mid-encode

    def _run(self, args, cwd, duration, on_progress):
        args = args[:-1] + ["-threads", str(self.cores)] + args[-1:]  # last arg is the output
        cmd = [self.ffmpeg, "-hide_banner", "-y", "-nostdin", "-nostats",
               "-loglevel", "error", "-progress", "pipe:1"] + args
        flags = vs.NO_WINDOW | (self.prio if IS_WIN else 0)
        self.proc = subprocess.Popen(
            cmd, cwd=cwd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace",
            creationflags=flags, bufsize=1)
        _limit_process(self.proc.pid, self.cores, self.prio)
        if self.paused:
            self._suspend(True)
        errors = []
        for line in self.proc.stdout:
            line = line.strip()
            if not line:
                continue
            if line.startswith(("out_time_us=", "out_time_ms=")):
                try:
                    t = int(line.split("=", 1)[1]) / 1e6
                except ValueError:
                    continue
                on_progress(min(max(t / duration, 0.0), 1.0))
            elif vs.PROGRESS_LINE.match(line):
                continue
            else:
                errors.append(line)
        rc = self.proc.wait()
        self.proc = None
        if self.cancelled:
            raise vs.Cancelled()
        if rc != 0:
            raise RuntimeError("\n".join(errors[-8:]) or f"FFmpeg exited with code {rc}")


def replace_in_place(original, out, permanent):
    """Put the shrunk file where the original was.

    The original goes to the Recycle Bin (local drives) or is deleted for good (`permanent`, used for
    network shares, which have no Recycle Bin; the window asks first). The shrunk file then takes the
    original's name (as .mp4) and keeps its 'modified' date. Returns (final_path, note).
    """
    if permanent:
        ds.delete_permanently(original)
        note = "Replaced the original (deleted for good: network drive)"
    else:
        if not ds.send_to_recycle_bin([original]):
            return out, "Kept the original: it couldn't go to the Recycle Bin"
        note = "Replaced the original (original in the Recycle Bin)"
    target = os.path.splitext(original)[0] + ".mp4"
    final = out
    if not os.path.exists(target):
        try:
            os.replace(out, target)
            final = target
        except OSError:
            note += "; saved as " + os.path.basename(out)
    else:
        note += "; saved as " + os.path.basename(out)
    try:
        st = os.stat(final)
        os.utime(final, (st.st_atime, ORIG_MTIME.pop(original, st.st_mtime)))
    except OSError:
        pass
    return final, note


ORIG_MTIME = {}


class ShrinkJob:
    """Shrinks a list of videos one after another on a background thread.

    Callbacks (called from that thread): on_item(index, state, text), on_progress(index, fraction),
    on_log(text), on_done(results). `results` is a list of dicts: path, ok, before, after, note.
    """

    def __init__(self, paths, settings, gpu=None, on_item=None, on_progress=None, on_log=None, on_done=None):
        self.paths = list(paths)
        self.settings = settings
        self.gpu = gpu
        self.on_item = on_item or (lambda *a: None)
        self.on_progress = on_progress or (lambda *a: None)
        self.on_log = on_log or (lambda *a: None)
        self.on_done = on_done or (lambda *a: None)
        self.encoder = None
        self.user_paused = False
        self.auto_paused = ""
        self.cancelled = False
        self._thread = None

    # -- control --------------------------------------------------------------
    def start(self):
        self._thread = threading.Thread(target=self._main, daemon=True)
        self._thread.start()
        threading.Thread(target=self._watch, daemon=True).start()

    def pause(self):
        self.user_paused = True
        if self.encoder:
            self.encoder.pause()

    def resume(self):
        self.user_paused = False
        if self.encoder and not self.auto_paused:
            self.encoder.resume()

    def cancel(self):
        self.cancelled = True
        if self.encoder:
            self.encoder.cancel()

    def set_budget(self, budget):
        if self.encoder:
            self.encoder.set_budget(budget)

    def running(self):
        return bool(self._thread and self._thread.is_alive())

    def _watch(self):
        """Every 5 s: pause FFmpeg while a game/full-screen app runs or the laptop is on battery."""
        while self.running():
            reason = ""
            if self.settings.get("pause_busy") and ds.user_is_busy():
                reason = "Paused while a game or full-screen app is running"
            elif self.settings.get("pause_battery") and ds.on_battery():
                reason = "Paused while on battery"
            if reason != self.auto_paused and self.encoder:
                self.auto_paused = reason
                if reason:
                    self.encoder.pause()
                    self.on_log(reason)
                elif not self.user_paused:
                    self.encoder.resume()
                    self.on_log("Resumed")
            time.sleep(5)

    # -- work -----------------------------------------------------------------
    def _main(self):
        results = []
        ffmpeg, ffprobe = find_ffmpeg()
        if not ffmpeg or not ffprobe:
            self.on_log("FFmpeg is missing")
            self.on_done([dict(path=p, ok=False, before=0, after=0, note="FFmpeg is missing") for p in self.paths])
            return
        s = self.settings
        vs_settings = dict(mode="percent", percent=s.get("shrink_percent", 40), size_mb=0, crf=23,
                           codec=s.get("codec", "h265"), preset="medium", height=s.get("height", 0),
                           audio_kbps=128, gpu=self.gpu)
        for i, path in enumerate(self.paths):
            if self.cancelled:
                break
            self.on_item(i, "work", "Reading")
            before = os.path.getsize(path) if os.path.exists(path) else 0
            try:
                ORIG_MTIME[path] = os.path.getmtime(path)
                info = vs.probe(ffprobe, path)
                self.encoder = BudgetEncoder(ffmpeg, self.on_log, s.get("budget", "balanced"))
                if self.user_paused or self.auto_paused:
                    self.encoder.paused = True
                out, after = self.encoder.encode(
                    path, info, vs_settings, None, lambda f, i=i: self.on_progress(i, f),
                    engine="cpu", hwdecode=bool(self.gpu))
                note = "Saved next to the original"
                if s.get("replace_original"):
                    if self._plays_ok(ffprobe, out, info["duration"]):
                        network = ds.is_network_path(path)
                        try:
                            out, note = replace_in_place(path, out, permanent=network)
                            if not os.path.exists(path) and s.get("keep_log", True):
                                ds.log_removal("replaced-by-shrunk" + ("-network" if network else ""), path, before)
                        except (OSError, PermissionError) as e:
                            note = f"Kept the original ({e})"
                    else:
                        note = "Kept the original: the shrunk copy didn't pass the check"
                results.append(dict(path=path, ok=True, before=before, after=after, out=out, note=note))
                self.on_item(i, "done", note)
            except vs.Cancelled:
                results.append(dict(path=path, ok=False, before=before, after=0, note="Cancelled"))
                self.on_item(i, "fail", "Cancelled")
                break
            except Exception as e:  # noqa: BLE001 - shown to the person, never crashes the app
                msg = vs.first_line(e)
                results.append(dict(path=path, ok=False, before=before, after=0, note=msg))
                self.on_item(i, "fail", msg)
            finally:
                self.encoder = None
        self.on_done(results)

    @staticmethod
    def _plays_ok(ffprobe, out, duration):
        """The new file opens and is as long as the original (within 1.5 s)."""
        try:
            info = vs.probe(ffprobe, out)
            return abs(info["duration"] - duration) <= max(1.5, duration * 0.01)
        except Exception:  # noqa: BLE001
            return False
