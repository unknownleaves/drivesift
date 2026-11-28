"""DriveSift: find what's eating your drives, then delete it, shrink it or clean it up.

Run with:  python drivesift.py      (Windows 10/11, Python 3.10+, PySide6)
"""
import ctypes
import os
import sys
import threading
import time

from PySide6.QtCore import QObject, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QIcon, QPainter, QPainterPath
from PySide6.QtWidgets import (QApplication, QButtonGroup, QComboBox, QFileDialog, QFrame, QGridLayout,
                               QHBoxLayout, QLabel, QLineEdit, QMainWindow, QMessageBox, QPushButton, QRadioButton,
                               QScrollArea, QSlider, QStackedWidget, QVBoxLayout, QWidget)

import drivesift_core as ds
import ds_widgets as w
import shrink_engine as se
import vidshrink_core as vs
from ds_widgets import C

GROUP_ORDER = ["video", "vm", "game", "windows", "zip", "temp", "iso", "apps", "other"]


# ----------------------------------------------------------------------------
# State shared by the pages, and the signals worker threads use to talk to the window
# ----------------------------------------------------------------------------

class Bridge(QObject):
    scan_progress = Signal(dict)
    scan_drive_done = Signal(dict)
    scan_finished = Signal(bool)
    temp_measured = Signal(str, object)
    temp_cleaned = Signal(object)
    shrink_item = Signal(int, str, str)
    shrink_progress = Signal(int, float)
    shrink_log = Signal(str)
    shrink_done = Signal(list)
    gpu_found = Signal(object)
    ffmpeg_progress = Signal(int, int)
    ffmpeg_done = Signal(str)
    folder_share = Signal(str, float)
    review_listed = Signal(str, list)
    share_checked = Signal(str, bool)
    changed = Signal()


class State:
    def __init__(self, settings=None):
        self.settings = settings if settings is not None else ds.Settings()
        self.bridge = Bridge()
        self.drives = []
        self.scan = {}          # root -> scan result
        self.temp = {}          # category key -> (bytes, files)
        self.temp_at = 0
        self.queue = []         # paths waiting to be shrunk
        self.gpu = None
        self.gpu_checked = False
        self.job = None
        self.scanning = False
        self._large = None

    def load(self):
        self.drives = self.list_drives()
        saved = ds.load_scan()
        roots = {d["root"] for d in self.drives}
        self.scan = {r: v for r, v in saved.items() if r in roots}
        self._large = None

    def list_drives(self):
        return ds.list_drives(self.settings.get("include_usb"), self.settings.get("shares", []))

    def kept(self):
        return {os.path.normcase(p) for p in self.settings.get("kept", [])}

    def is_kept(self, path, kept=None):
        """True if the person marked this file, or a folder it's in, as Keep."""
        kept = self.kept() if kept is None else kept
        p = os.path.normcase(path)
        return any(p == k or p.startswith(k.rstrip("\\/") + os.sep) for k in kept)

    def keep(self, paths):
        cur = list(self.settings.get("kept", []))
        cur += [p for p in paths if os.path.normcase(p) not in {os.path.normcase(c) for c in cur}]
        self.settings.set("kept", cur)
        self._large = None

    def unkeep(self, paths):
        drop = {os.path.normcase(p) for p in paths}
        self.settings.set("kept", [p for p in self.settings.get("kept", []) if os.path.normcase(p) not in drop])
        self._large = None

    def is_network(self, path):
        return ds.is_network_path(path, self.drives)

    def drive_by_root(self, root):
        return next((d for d in self.drives if d["root"] == root), None)

    def large_files(self):
        """Every tracked file >= 1 GB across drives, with a 'locked' reason (or None)."""
        if self._large is None:
            out = []
            for res in self.scan.values():
                for f in res.get("large", []):
                    if not os.path.exists(f["path"]):
                        continue
                    f = dict(f)
                    f["locked"] = ds.check_removable(f["path"])
                    out.append(f)
            out.sort(key=lambda f: -f["size"])
            self._large = out
        return self._large

    def forget(self, paths, sizes=None):
        """Drop removed files/folders from the saved scan (and take their size off the folders above)."""
        gone = {os.path.normcase(p) for p in paths}

        def under(p):
            q = os.path.normcase(p)
            return q in gone or any(q.startswith(g.rstrip("\\/") + os.sep) for g in gone)
        for res in self.scan.values():
            res["large"] = [f for f in res.get("large", []) if not under(f["path"])]
            dirs = res.get("dirs", {})
            for p in list(dirs):
                if under(p):
                    del dirs[p]
            for path, size in (sizes or {}).items():
                parent = os.path.dirname(os.path.normpath(path))
                while parent in dirs or (parent and os.path.normcase(parent).startswith(
                        os.path.normcase(os.path.normpath(res["root"])))):
                    if parent in dirs:
                        dirs[parent] = max(0, dirs[parent] - size)
                    up = os.path.dirname(parent)
                    if up == parent:
                        break
                    parent = up
        self.queue = [p for p in self.queue if os.path.normcase(p) not in gone]
        ds.save_scan(self.scan)
        self._large = None
        self.bridge.changed.emit()

    def threshold(self):
        return self.settings.get("threshold_gb", 2) * ds.GB

    def over_threshold(self):
        t = self.threshold()
        kept = self.kept()
        return [f for f in self.large_files() if f["size"] >= t and not (kept and self.is_kept(f["path"], kept))]

    def temp_total(self, only_checked=False):
        skip = set(self.settings.get("temp_unchecked", [])) if only_checked else set()
        return sum(v[0] for k, v in self.temp.items() if k not in skip)

    def last_scan_time(self):
        return max((r.get("when", 0) for r in self.scan.values()), default=0)


def process_io_read():
    """Bytes this process has read so far (for the scan screen's disk meter)."""
    if os.name != "nt":
        return 0

    class IO(ctypes.Structure):
        _fields_ = [(n, ctypes.c_ulonglong) for n in ("ReadOp", "WriteOp", "OtherOp", "Read", "Write", "Other")]
    io = IO()
    try:
        from ctypes import wintypes
        k = ctypes.windll.kernel32
        k.GetCurrentProcess.restype = wintypes.HANDLE
        k.GetProcessIoCounters(wintypes.HANDLE(k.GetCurrentProcess()), ctypes.byref(io))
        return io.Read + io.Other
    except (OSError, AttributeError):
        return 0


class SystemCpu:
    """Whole-PC CPU use, from GetSystemTimes (used for the live load chart while shrinking)."""

    def __init__(self):
        self.last = None

    def sample(self):
        if os.name != "nt":
            return 0.0
        idle, kern, user = (ctypes.c_ulonglong() for _ in range(3))
        try:
            ctypes.windll.kernel32.GetSystemTimes(ctypes.byref(idle), ctypes.byref(kern), ctypes.byref(user))
        except (OSError, AttributeError):
            return 0.0
        now = (idle.value, kern.value + user.value)
        val = 0.0
        if self.last:
            di, dt = now[0] - self.last[0], now[1] - self.last[1]
            val = 1 - di / dt if dt else 0.0
        self.last = now
        return max(0.0, min(val, 1.0))


def ask(parent, title, text, yes="Yes", no="Cancel", danger=False):
    box = QMessageBox(parent)
    box.setWindowTitle(title)
    box.setIcon(QMessageBox.Warning if danger else QMessageBox.Question)
    box.setText(text)
    y = box.addButton(yes, QMessageBox.AcceptRole)
    n = box.addButton(no, QMessageBox.RejectRole)
    box.setDefaultButton(n if danger else y)
    box.exec()
    return box.clickedButton() is y


def tell(parent, title, text):
    QMessageBox.information(parent, title, text)


def scroll_page(margins=(36, 22, 36, 32), spacing=18):
    """A page that scrolls when the window is small. Returns (page, content layout)."""
    page = QScrollArea()
    page.setWidgetResizable(True)
    page.setFrameShape(QFrame.NoFrame)
    inner = QWidget()
    inner.setObjectName("page")
    lay = QVBoxLayout(inner)
    lay.setContentsMargins(*margins)
    lay.setSpacing(spacing)
    page.setWidget(inner)
    return page, lay


def header(title, sub=""):
    t = w.label(title, "h1")
    s = w.label(sub, "sub", wrap=True, rich=True)
    box, lay = w.vbox(t, s, spacing=4)
    return box, t, s


def clear(layout):
    while layout.count():
        item = layout.takeAt(0)
        if item.widget():
            item.widget().deleteLater()
        elif item.layout():
            clear(item.layout())


# ----------------------------------------------------------------------------
# Sidebar
# ----------------------------------------------------------------------------

class Sidebar(QWidget):
    def __init__(self, go):
        super().__init__()
        self.setObjectName("sidebar")
        self.setAttribute(Qt.WA_StyledBackground, True)
        self.setFixedWidth(232)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(14, 18, 14, 20)
        lay.setSpacing(4)
        icon = QLabel()
        icon.setPixmap(w.app_icon_pixmap(34))
        names, _ = w.vbox(w.styled("DriveSift", 17, 800), w.styled("Storage clean-up", 11, 600, C["muted"]),
                          spacing=0)
        brand, bl = w.hbox(icon, names, None, spacing=10, margins=(8, 4, 8, 22))
        lay.addWidget(brand)
        self.buttons = {}
        self.badges = {}
        group = QButtonGroup(self)
        group.setExclusive(True)
        for key, text, badge in (("overview", "Overview", None), ("scan", "Scan drives", None),
                                 ("large", "Large files", ("#11384A", "#67E8F9")),
                                 ("review", "Review drive", None),
                                 ("shrink", "Shrink videos", None),
                                 ("temp", "Temp cleaner", ("#123A2C", "#7EE2B8")), ("settings", "Settings", None)):
            b = QPushButton(text)
            b.setObjectName("nav")
            b.setCheckable(True)
            b.setIcon(w.nav_icon(key))
            b.setIconSize(w.QSize(18, 18))
            b.setCursor(Qt.PointingHandCursor)
            b.clicked.connect(lambda _=False, k=key: go(k))
            group.addButton(b)
            if badge:
                bl2 = QHBoxLayout(b)
                bl2.setContentsMargins(0, 0, 10, 0)
                bl2.addStretch(1)
                chip = QLabel("")
                chip.setFont(w.font(11, 600, mono=True))
                chip.setStyleSheet(f"background: {badge[0]}; color: {badge[1]}; border-radius: 10px; padding: 0 7px;")
                chip.setFixedHeight(20)
                chip.setAlignment(Qt.AlignCenter)
                chip.setAttribute(Qt.WA_TransparentForMouseEvents)
                chip.hide()
                bl2.addWidget(chip, 0, Qt.AlignVCenter)
                self.badges[key] = chip
            lay.addWidget(b)
            self.buttons[key] = b
        lay.addStretch(1)
        eco, el = w.card("inner", pad=(14, 14, 14, 14), spacing=10)
        self.eco_dot = w.Dot(C["green"])
        top, _ = w.hbox(self.eco_dot, w.styled("Eco mode", 12, 700, C["green_t"]), None, spacing=8)
        el.addWidget(top)
        self.eco_text = QLabel("")
        self.eco_text.setTextFormat(Qt.RichText)
        self.eco_text.setStyleSheet(f"color: {C['muted']}; font-size: 12px;")
        el.addWidget(self.eco_text)
        self.eco_bar = w.Bar([(0.02, C["green"])], height=6, gap=0)
        el.addWidget(self.eco_bar)
        lay.addWidget(eco)
        self.meter = ds.ProcessMeter()
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.update_eco)
        self.update_eco()

    def showEvent(self, e):
        self.timer.start(3000)

    def hideEvent(self, e):
        self.timer.stop()

    def update_eco(self):
        if self.window().windowState() & Qt.WindowMinimized:
            return
        cpu, mem = self.meter.sample()
        mono = f"font-family: '{w.MONO}'; color: {C['text']};"
        mem_txt = f"{mem / 1024 ** 2:.0f} MB" if mem else "—"
        self.eco_text.setText(f"Idle: <span style=\"{mono}\">{cpu:.1f}% CPU · {mem_txt}</span>")
        self.eco_bar.set_segments([(max(cpu, 1.0), C["green"])], total=100, animate=False)

    def select(self, key):
        self.buttons[key].setChecked(True)

    def set_badge(self, key, text):
        chip = self.badges[key]
        chip.setText(text)
        chip.setVisible(bool(text))


# ----------------------------------------------------------------------------
# Overview
# ----------------------------------------------------------------------------

class LegendLink(w.ClickableRow):
    def __init__(self, color, go):
        super().__init__()
        self.setCursor(Qt.PointingHandCursor)
        self.setStyleSheet("background: transparent; border: 0;")
        lay = QHBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(8)
        lay.addWidget(w.Swatch(color))
        self.text = w.styled("", 13)
        self.value = w.styled("", 13, 700, mono=True)
        lay.addWidget(self.text)
        lay.addWidget(self.value)
        self.clicked.connect(go)

    def set(self, text, value):
        self.text.setText(text)
        self.value.setText(value)


class DriveCard(QFrame):
    def __init__(self, drive, large_count, temp_bytes, index=0):
        super().__init__()
        self.setObjectName("card")
        lay = QHBoxLayout(self)
        lay.setContentsMargins(20, 20, 20, 20)
        lay.setSpacing(18)
        frac = drive["used"] / drive["total"] if drive["total"] else 0
        if frac >= 0.85:
            col, tcol, state = C["pink"], C["pink_t"], "Almost full"
        else:
            col, tcol = ((C["cyan"], C["cyan_t"]), (C["violet"], C["lav"]))[index % 2]
            state = "Healthy" if frac < 0.75 else "Getting full"
        self.ring = w.Ring(frac, col, 120)
        lay.addWidget(self.ring)
        name = ds.drive_name(drive)
        if drive.get("network") and not drive.get("online"):
            col, tcol, state = C["faint"], C["muted"], "Offline"
            self.ring.set_value(0, col)
        extra = f"{large_count} large file{'s' if large_count != 1 else ''}"
        if temp_bytes:
            extra += f" · {ds.fmt_size(temp_bytes)} temp"
        title = w.styled(name, 18, 800, elide=True)
        if drive.get("network"):
            ic = QLabel()
            ic.setPixmap(w.svg_icon("network", C["muted"], 16))
            title, _ = w.hbox(ic, title, spacing=6, stretch_at=1)
        info, il = w.vbox(w.styled(state, 12, 700, tcol), title,
                          w.styled(f"{drive['media']} · {ds.fmt_size(drive['used'])} of {ds.fmt_size(drive['total'])}"
                                   if drive.get("online", True) else
                                   f"{drive['media']} · can't be reached right now", 12, 500, C["muted"]),
                          w.styled(extra, 12, 500, C["soft"]), spacing=6)
        lay.addWidget(info, 1)


class OverviewPage(QWidget):
    def __init__(self, state, go):
        super().__init__()
        self.state, self.go = state, go
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        page, lay = scroll_page(spacing=22)
        outer.addWidget(page)
        head, _, self.sub = header("Overview")
        self.scan_btn = w.button("  Scan all drives", "primary", lambda: go("scan", start=True))
        self.scan_btn.setIcon(QIcon(w.svg_icon("scan", "#FFFFFF", 16, 2.4)))
        row, _ = w.hbox(head, None, self.scan_btn, spacing=16, stretch_at=0)
        lay.addWidget(row)

        hero, hl = w.card(spacing=16, pad=(24, 22, 24, 22))
        self.hero_title = w.label("SPACE YOU CAN WIN BACK", "eyebrow")
        self.hero_title.setStyleSheet(f"color: {C['muted']}; font-size: 13px; font-weight: 700; letter-spacing: 1px;")
        self.hero_num = QLabel()
        self.hero_num.setTextFormat(Qt.RichText)
        self.hero_pct = w.styled("", 13, 600, C["green_t"])
        top, _ = w.hbox(self.hero_title, 8, self.hero_num, 8, self.hero_pct, None, spacing=12)
        hl.addWidget(top)
        self.hero_bar = w.Bar([], height=18, gap=3)
        hl.addWidget(self.hero_bar)
        self.leg_large = LegendLink(C["cyan"], lambda: go("large"))
        self.leg_shrink = LegendLink(C["violet"], lambda: go("shrink"))
        self.leg_temp = LegendLink(C["green"], lambda: go("temp"))
        legend, _ = w.hbox(self.leg_large, 28, self.leg_shrink, 28, self.leg_temp, None, spacing=0)
        hl.addWidget(legend)
        lay.addWidget(hero)

        self.drives_box = QWidget()
        self.drives_grid = QGridLayout(self.drives_box)
        self.drives_grid.setContentsMargins(0, 0, 0, 0)
        self.drives_grid.setSpacing(16)
        lay.addWidget(self.drives_box)

        bottom = QHBoxLayout()
        bottom.setSpacing(16)
        tm, tl = w.card(pad=(22, 20, 22, 20))
        self.tm_title = w.label("Where the space goes", "h2")
        self.tm_drive = QComboBox()
        self.tm_drive.setFixedWidth(170)
        self.tm_drive.currentIndexChanged.connect(self.fill_treemap)
        th, _ = w.hbox(self.tm_title, 10, w.label("hover a block for details", "muted"), None, self.tm_drive,
                       spacing=0)
        tl.addWidget(th)
        self.treemap = w.Treemap()
        tl.addWidget(self.treemap, 1)
        bottom.addWidget(tm, 3)
        big, self.big_lay = w.card(pad=(22, 20, 22, 20), spacing=12)
        self.see_all = w.button("See all", "link", lambda: go("large"))
        bh, _ = w.hbox(w.label("Biggest files", "h2"), None, self.see_all)
        self.big_lay.addWidget(bh)
        self.big_rows = QVBoxLayout()
        self.big_rows.setSpacing(12)
        self.big_lay.addLayout(self.big_rows)
        self.big_lay.addStretch(1)
        bottom.addWidget(big, 2)
        lay.addLayout(bottom)
        lay.addStretch(1)

    def refresh(self):
        st = self.state
        drives = st.drives
        when = st.last_scan_time()
        total_files = sum(r.get("files", 0) for r in st.scan.values())
        sub = (f"Last scan {ds.fmt_ago(when)} · {len(drives)} drive{'s' if len(drives) != 1 else ''} · "
               f"{ds.fmt_count(total_files)} files") if when else \
            f"{len(drives)} drive{'s' if len(drives) != 1 else ''} found · not scanned yet"
        if st.settings.get("temp_remind", True) and st.temp_total() > 5 * ds.GB:
            sub += f" · <span style='color:{C['green_t']}'>temp files are over 5 GB</span>"
        self.sub.setText(sub)

        files = [f for f in st.over_threshold() if not f["locked"]]
        pct = st.settings.get("shrink_percent", 40) / 100
        other = sum(f["size"] for f in files if f["kind"] != "video")
        vids = sum(f["size"] for f in files if f["kind"] == "video")
        save = vids * (1 - pct)
        temp = st.temp_total(only_checked=True)
        total = other + save + temp
        mono = f"font-family:'{w.MONO}';"
        if when:
            self.hero_num.setText(f"<span style=\"{mono} font-size:44px; font-weight:800;\">{ds.gb(total)}</span>"
                                  f"<span style=\"{mono} font-size:22px; color:{C['muted']};\"> GB</span>")
            cap = sum(d["total"] for d in drives) or 1
            self.hero_pct.setText(f"≈ {total / cap * 100:.0f}% of all your storage")
        else:
            self.hero_num.setText(f"<span style=\"font-size:20px; font-weight:700; color:{C['soft']};\">"
                                  "Scan your drives to see what you can win back</span>")
            self.hero_pct.setText("")
        self.hero_bar.set_segments([(other, C["cyan"]), (save, C["violet"]), (temp, C["green"])],
                                   total=total or 1)
        lim = st.settings.get("threshold_gb", 2)
        self.leg_large.set(f"Other large files over {lim} GB", f"{ds.gb(other)} GB")
        self.leg_shrink.set("Saved by shrinking videos", f"~{ds.gb(save)} GB")
        self.leg_temp.set("Temp & cache files", f"{ds.gb(temp)} GB")

        clear(self.drives_grid)
        cols = 3 if self.width() < 400 else max(1, min(3, (self.width() - 72) // 300))
        sysdrive = (os.environ.get("SystemDrive") or "C:")[0]
        healthy_index = 0
        for i, d in enumerate(drives):
            n = sum(1 for f in st.over_threshold() if f["path"].upper().startswith(d["root"].upper()))
            tb = st.temp_total() if d["letter"] == sysdrive else 0
            card = DriveCard(d, n, tb, healthy_index)
            healthy_index += d["used"] / d["total"] < 0.85 if d["total"] else 1
            self.drives_grid.addWidget(card, i // cols, i % cols)
        for c in range(cols):
            self.drives_grid.setColumnStretch(c, 1)

        self.tm_drive.blockSignals(True)
        cur = self.tm_drive.currentData()
        self.tm_drive.clear()
        for d in drives:
            if d["root"] in st.scan:
                self.tm_drive.addItem(ds.drive_name(d), d["root"])
        idx = max(0, self.tm_drive.findData(cur))
        self.tm_drive.setCurrentIndex(idx)
        self.tm_drive.blockSignals(False)
        self.fill_treemap()

        clear(self.big_rows)
        top = st.over_threshold()[:5]
        self.see_all.setText(f"See all {len(st.over_threshold())}")
        biggest = top[0]["size"] if top else 1
        for i, f in enumerate(top):
            name = w.styled(f["name"], 13, elide=True)
            r, _ = w.hbox(name, None, w.styled(ds.fmt_size(f["size"]), 13, 700, mono=True), spacing=12, stretch_at=0)
            bar = w.Bar([(f["size"], ds.KINDS[f["kind"]][1])], height=6, gap=0)
            bar.set_segments([(f["size"], ds.KINDS[f["kind"]][1])], total=biggest)
            bar.replay(i * 0.1)
            box, _ = w.vbox(r, bar, spacing=4)
            self.big_rows.addWidget(box)
        if not top:
            self.big_rows.addWidget(w.label("Nothing over the limit yet. Run a scan to look.", "muted", wrap=True))
        self.ring_replay()

    def ring_replay(self):
        for i in range(self.drives_grid.count()):
            card = self.drives_grid.itemAt(i).widget()
            if isinstance(card, DriveCard):
                card.ring.replay(i * 0.1)

    def fill_treemap(self):
        root = self.tm_drive.currentData()
        res = self.state.scan.get(root, {})
        groups = res.get("groups", {})
        items = [(ds.GROUPS[g], groups.get(g, 0), ds.GROUP_TILES[g]) for g in GROUP_ORDER if groups.get(g)]
        self.treemap.set_items(items)
        self.tm_title.setText("Where the space goes")


# ----------------------------------------------------------------------------
# Scanning
# ----------------------------------------------------------------------------

class Meter(QWidget):
    def __init__(self, name, color):
        super().__init__()
        lay = QHBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(12)
        n = w.styled(name, 12, 500, C["soft"])
        n.setFixedWidth(70)
        self.bar = w.Bar([(0, color)], height=6, gap=0)
        self.color = color
        self.val = w.styled("", 12, 500, mono=True)
        self.val.setFixedWidth(90)
        self.val.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        lay.addWidget(n)
        lay.addWidget(self.bar, 1)
        lay.addWidget(self.val)

    def set(self, frac, text):
        self.bar.set_segments([(max(frac, 0.01), self.color)], total=1, animate=False)
        self.val.setText(text)


class ScanPage(QWidget):
    def __init__(self, state, go):
        super().__init__()
        self.state, self.go = state, go
        self.control = None
        self.used_total = 1
        self.done_bytes = 0
        self.started = 0
        self.found = []
        self.cpu = ds.ProcessMeter()
        self.io_last = (0, time.monotonic())
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        page, lay = scroll_page(spacing=22)
        outer.addWidget(page)
        head, self.title, self.sub = header("Scan your drives",
                                            "Reads folder listings only: no file is opened or changed")
        self.pause_btn = w.button("Pause", "ghost", self.toggle_pause)
        self.cancel_btn = w.button("Cancel", "danger", self.cancel)
        self.start_btn = w.button("Start scan", "primary", self.start)
        row, _ = w.hbox(head, None, self.pause_btn, self.cancel_btn, self.start_btn, spacing=12, stretch_at=0)
        lay.addWidget(row)

        body = QHBoxLayout()
        body.setSpacing(16)
        left, ll = w.card(pad=(28, 28, 28, 28), spacing=22)
        self.radar = w.Radar(300)
        ll.addWidget(self.radar, 0, Qt.AlignHCenter)
        self.bar = w.Bar([(0, C["cyan"])], height=10, gap=0)
        ll.addWidget(self.bar)
        self.path = w.styled("", 12, 500, C["muted"], mono=True, elide=True)
        ll.addWidget(self.path)
        ll.addStretch(1)
        body.addWidget(left, 1)

        right = QVBoxLayout()
        right.setSpacing(16)
        tiles = QHBoxLayout()
        tiles.setSpacing(12)
        self.t_files = self._tile(tiles, "Files read", C["text"])
        self.t_large = self._tile(tiles, "Over the limit", C["cyan_t"])
        self.t_temp = self._tile(tiles, "Temp found", C["green_t"])
        right.addLayout(tiles)
        sp, sl = w.card(pad=(18, 16, 18, 16), spacing=8)
        self.rate = w.styled("", 13, 500, C["cyan_t"], mono=True)
        h, _ = w.hbox(w.styled("Files per second", 13, 700), None, self.rate)
        sl.addWidget(h)
        self.spark = w.Sparkline(C["cyan"])
        sl.addWidget(self.spark)
        right.addWidget(sp)
        rs, rl = w.card(pad=(18, 16, 18, 16), spacing=12)
        h, _ = w.hbox(w.Dot(C["green"]), w.styled("Light on your PC", 13, 700), None,
                      w.styled("Low priority · pauses while you game", 12, 500, C["muted"]), spacing=8)
        rl.addWidget(h)
        self.m_cpu = Meter("CPU", C["green"])
        self.m_mem = Meter("Memory", C["green"])
        self.m_disk = Meter("Disk read", C["cyan"])
        for m in (self.m_cpu, self.m_mem, self.m_disk):
            rl.addWidget(m)
        right.addWidget(rs)
        fc, self.found_lay = w.card(pad=(18, 14, 18, 14), spacing=8)
        self.found_lay.addWidget(w.styled("Just found", 13, 700))
        self.found_rows = QVBoxLayout()
        self.found_rows.setSpacing(8)
        self.found_lay.addLayout(self.found_rows)
        right.addWidget(fc)
        right.addStretch(1)
        body.addLayout(right, 1)
        lay.addLayout(body)
        lay.addStretch(1)

        self.timer = QTimer(self)
        self.timer.timeout.connect(self.sample)
        b = state.bridge
        b.scan_progress.connect(self.on_progress)
        b.scan_drive_done.connect(self.on_drive_done)
        b.scan_finished.connect(self.on_finished)
        self.set_running(False)

    def _tile(self, row, name, color):
        f, l = w.card(pad=(16, 16, 16, 16), spacing=6)
        l.addWidget(w.styled(name, 12, 700, C["muted"]))
        v = w.styled("—", 24, 800, color, mono=True)
        l.addWidget(v)
        row.addWidget(f, 1)
        return v

    def set_running(self, on):
        self.pause_btn.setVisible(on)
        self.cancel_btn.setVisible(on)
        self.start_btn.setVisible(not on)
        self.radar.set_active(on)
        self.bar.set_striped(on)
        if on:
            self.timer.start(1000)
        else:
            self.timer.stop()

    def start(self, roots=None):
        st = self.state
        if st.scanning:
            return
        st.drives = st.list_drives()
        if roots is None:
            chosen = st.settings.get("drives")
            roots = [d["root"] for d in st.drives if d.get("online", True) and
                     ((chosen is None and not d.get("network")) or (chosen is not None and d["root"] in chosen))]
        roots = [r for r in roots if st.drive_by_root(r)]
        if not roots:
            tell(self, "Scan", "No drives are selected, or they can't be reached. Pick drives in Settings.")
            return
        st.scanning = True
        self.roots = roots
        self.used_total = sum(st.drive_by_root(r)["used"] for r in roots) or 1
        self.done_bytes = 0
        self.started = time.monotonic()
        self.found = []
        self.drive_index = 0
        clear(self.found_rows)
        self.spark.values = []
        self.control = ds.ScanControl()
        self.pause_btn.setText("Pause")
        self.set_running(True)
        self._title_for(0)
        self.t_temp.setText(ds.fmt_size(st.temp_total()) if st.temp else "—")
        threading.Thread(target=self._work, args=(roots, self.control), daemon=True).start()

    def _title_for(self, i):
        d = self.state.drive_by_root(self.roots[i])
        name = ds.drive_name(d)
        if d.get("network"):
            name += " (network)"
        more = f" · drive {i + 1} of {len(self.roots)}" if len(self.roots) > 1 else ""
        self.title.setText(f"Scanning {name}")
        self.sub.setText("Reads folder listings only, so nothing is opened or changed" + more)

    def _work(self, roots, control):
        st = self.state
        b = st.bridge
        for i, root in enumerate(roots):
            if control.stop:
                break
            res = ds.scan_drive(root, st.settings.get("excluded", []), control,
                                lambda d, i=i: b.scan_progress.emit(dict(d, drive=i)),
                                st.settings.get("low_priority", True))
            if not res["stopped"]:
                b.scan_drive_done.emit(res)
        b.scan_finished.emit(control.stop)

    def on_progress(self, d):
        if d["drive"] != self.drive_index:
            self.drive_index = d["drive"]
            self._title_for(d["drive"])
        done = self.done_bytes + d["bytes"]
        frac = min(done / self.used_total, 0.99)
        self.radar.percent = int(frac * 100)
        el = time.monotonic() - self.started
        if frac > 0.03 and el > 2:
            left = el / frac * (1 - frac)
            self.radar.eta = f"about {int(left)} s left" if left < 90 else f"about {int(left / 60) + 1} min left"
        else:
            self.radar.eta = "starting…"
        self.radar.update()
        self.bar.set_segments([(frac, C["cyan"])], total=1, animate=False)
        self.path.setText(d["folder"])
        self.t_files.setText(ds.fmt_count(d["files"] + sum(r.get("files", 0) for r in self._done_results())))
        lim = self.state.threshold()
        for f in d["large"]:
            if f["size"] >= lim and f["path"] not in {x["path"] for x in self.found}:
                self.found.append(f)
                self.radar.add_blip(ds.KINDS[f["kind"]][1])
                self._show_found(f)
        self.t_large.setText(str(len(self.found)))
        if d["rate"]:
            self.rate.setText(f"{d['rate']:,.0f} /s")

    def _done_results(self):
        return [self.state.scan[r] for r in self.roots[:self.drive_index] if r in self.state.scan]

    def _show_found(self, f):
        row, _ = w.hbox(w.Swatch(ds.KINDS[f["kind"]][1], 8, 8, 2), w.styled(f["name"], 13, elide=True),
                        w.styled(ds.fmt_size(f["size"]), 13, 700, mono=True), spacing=10, stretch_at=1)
        self.found_rows.insertWidget(0, row)
        while self.found_rows.count() > 3:
            item = self.found_rows.takeAt(self.found_rows.count() - 1)
            item.widget().deleteLater()

    def sample(self):
        cpu, mem = self.cpu.sample()
        self.m_cpu.set(cpu / 100, f"{cpu:.1f}%")
        self.m_mem.set(mem / (1024 ** 3), f"{mem / 1024 ** 2:.0f} MB" if mem else "—")
        now_b, now_t = process_io_read(), time.monotonic()
        rate = (now_b - self.io_last[0]) / max(now_t - self.io_last[1], 1e-3)
        self.io_last = (now_b, now_t)
        self.m_disk.set(rate / (200 * 1024 ** 2), f"{rate / 1024 ** 2:.0f} MB/s")
        txt = self.rate.text().replace(",", "").replace(" /s", "")
        try:
            self.spark.push(float(txt))
        except ValueError:
            pass
        st = self.state
        if self.control and st.settings.get("pause_busy") and self.pause_btn.text() == "Pause":
            busy = ds.user_is_busy()
            if busy and self.control.run.is_set():
                self.control.run.clear()
                self.sub.setText("Paused while a game or full-screen app is running")
            elif not busy and not self.control.run.is_set():
                self.control.run.set()
                self._title_for(self.drive_index)

    def on_drive_done(self, res):
        st = self.state
        st.scan[res["root"]] = res
        st._large = None
        self.done_bytes += res["bytes"]

    def toggle_pause(self):
        if not self.control:
            return
        if self.control.run.is_set():
            self.control.run.clear()
            self.pause_btn.setText("Resume")
            self.radar.set_active(False)
            self.bar.set_striped(False)
        else:
            self.control.run.set()
            self.pause_btn.setText("Pause")
            self.radar.set_active(True)
            self.bar.set_striped(True)

    def cancel(self):
        if self.control:
            self.control.stop = True
            self.control.run.set()

    def on_finished(self, stopped):
        st = self.state
        st.scanning = False
        self.set_running(False)
        ds.save_scan(st.scan)
        st._large = None
        if stopped:
            self.title.setText("Scan cancelled")
            self.sub.setText("Results from drives that finished are kept")
        else:
            self.radar.percent = 100
            self.radar.eta = "done"
            self.radar.update()
            self.bar.set_segments([(1, C["cyan"])], total=1, animate=False)
            self.title.setText("Scan complete")
            self.sub.setText(f"{len(st.over_threshold())} files over the limit")
        st.bridge.changed.emit()
        if not stopped:
            back, self.back = getattr(self, "back", None), None
            self.go(back or ("large" if st.over_threshold() else "overview"))

    def stop(self):
        self.cancel()


# ----------------------------------------------------------------------------
# Large files
# ----------------------------------------------------------------------------

class FileRow(w.ClickableRow):
    COLS = (36, 0, 190, 110)

    def __init__(self, f, checked, selected, on_check):
        super().__init__()
        self.f = f
        self.setObjectName("rowSel" if selected else "row")
        self.setCursor(Qt.PointingHandCursor)
        lay = QHBoxLayout(self)
        lay.setContentsMargins(18, 10, 18, 10)
        lay.setSpacing(12)
        self.check = w.Check("", checked)
        self.check.setFixedWidth(24)
        self.check.setEnabled(not f["locked"])
        self.check.setToolTip(f["locked"] or "")
        self.check.toggled.connect(lambda on: on_check(f, on))
        lay.addWidget(self.check)
        lay.addSpacing(0)
        col = ds.KINDS[f["kind"]][1]
        name = w.styled(f["name"], 14, 700, elide=True)
        folder = w.styled(os.path.dirname(f["path"]) + os.sep, 12, 500, C["muted"], mono=True, elide=True)
        nb, _ = w.vbox(name, folder, spacing=3)
        nr, _ = w.hbox(w.Swatch(col), nb, spacing=12, stretch_at=1)
        lay.addWidget(nr, 1)
        size_lb = w.styled(f"{ds.gb(f['size'])} GB", 13, 700, mono=True)
        self.bar = w.Bar([(f["size"], col)], height=6, gap=0)
        sb, _ = w.vbox(size_lb, self.bar, spacing=5)
        sb.setFixedWidth(190)
        lay.addWidget(sb)
        date = w.styled(ds.fmt_ago(f["mtime"]), 12, 500, C["soft"])
        date.setFixedWidth(110)
        date.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        lay.addWidget(date)


def remove_paths(parent, state, items):
    """Remove [(path, size)] after one confirmation: local items go to the Recycle Bin, items on network
    drives (which have no Recycle Bin) are deleted for good. Returns the paths that are gone."""
    local = [(p, sz) for p, sz in items if not state.is_network(p)]
    net = [(p, sz) for p, sz in items if state.is_network(p)]
    total = sum(sz for _, sz in items)
    what = os.path.basename(items[0][0]) if len(items) == 1 else f"{len(items)} items"
    text = f"Remove {what} ({ds.fmt_size(total)})?\n\n"
    if local:
        text += (f"{len(local)} on this PC go to the Recycle Bin, so you can restore them. If one is too big for "
                 "the Recycle Bin, Windows asks before deleting it for good.\n\n")
    if net:
        text += (f"{len(net)} on network drives ({ds.fmt_size(sum(sz for _, sz in net))}) will be DELETED FOR GOOD: "
                 "network drives have no Recycle Bin.")
    if not ask(parent, "Remove", text.strip(), "Delete for good" if net else "Move to Recycle Bin", danger=bool(net)):
        return []
    gone, errors = [], []
    if local:
        try:
            gone += ds.send_to_recycle_bin([p for p, _ in local])
        except (OSError, PermissionError) as e:
            errors.append(str(e))
    for p, _ in net:
        try:
            ds.delete_permanently(p)
            gone.append(p)
        except (OSError, PermissionError) as e:
            errors.append(str(e))
    sizes = dict(items)
    if state.settings.get("keep_log", True):
        for p in gone:
            ds.log_removal("deleted-network" if state.is_network(p) else "recycled", p, sizes.get(p, 0))
    if gone:
        state.forget(gone, {p: sizes.get(p, 0) for p in gone})
    if errors:
        tell(parent, "Some items were not removed", "\n".join(errors[:8]))
    return gone


class LargeFilesPage(QWidget):
    def __init__(self, state, go):
        super().__init__()
        self.state, self.go = state, go
        self.checked = set()
        self.sel = None
        outer = QVBoxLayout(self)
        outer.setContentsMargins(36, 22, 36, 24)
        outer.setSpacing(18)
        head, _, self.sub = header("Large files")
        seg = QFrame()
        seg.setObjectName("inner")
        seg.setStyleSheet(f"QFrame#inner {{ background: {C['panel']}; border-radius: 12px; }}")
        sl = QHBoxLayout(seg)
        sl.setContentsMargins(4, 4, 4, 4)
        sl.setSpacing(4)
        self.seg_group = QButtonGroup(self)
        for v in (2, 3, 5, 10):
            b = w.button(f"{v} GB+", "seg", lambda _=False, v=v: self.set_threshold(v))
            b.setCheckable(True)
            self.seg_group.addButton(b, v)
            sl.addWidget(b)
        row, _ = w.hbox(head, None, seg, spacing=14, stretch_at=0)
        outer.addWidget(row)

        body = QHBoxLayout()
        body.setSpacing(16)
        lst = QFrame()
        lst.setObjectName("card")
        ll = QVBoxLayout(lst)
        ll.setContentsMargins(0, 0, 0, 0)
        ll.setSpacing(0)
        hdr = QWidget()
        hdr.setStyleSheet(f"border-bottom: 1px solid {C['line']};")
        hl = QHBoxLayout(hdr)
        hl.setContentsMargins(18, 12, 18, 12)
        hl.setSpacing(12)
        for text, width, align in (("", 24, Qt.AlignLeft), ("FILE & FOLDER", 0, Qt.AlignLeft),
                                   ("SIZE", 190, Qt.AlignLeft), ("LAST CHANGED", 110, Qt.AlignRight)):
            lb = w.label(text, "eyebrow")
            lb.setAlignment(align)
            lb.setStyleSheet(f"color: {C['muted']}; font-size: 11px; font-weight: 800; border: 0;")
            if width:
                lb.setFixedWidth(width)
            hl.addWidget(lb, 0 if width else 1)
        ll.addWidget(hdr)
        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QFrame.NoFrame)
        self.scroll.setStyleSheet(f"QScrollArea, QScrollArea > QWidget > QWidget {{ background: {C['panel']}; }}")
        inner = QWidget()
        self.rows = QVBoxLayout(inner)
        self.rows.setContentsMargins(0, 0, 0, 0)
        self.rows.setSpacing(0)
        self.scroll.setWidget(inner)
        ll.addWidget(self.scroll, 1)
        foot = QFrame()
        foot.setStyleSheet(f"QFrame {{ background: {C['card']}; border-top: 1px solid {C['line']}; "
                           "border-bottom-left-radius: 18px; border-bottom-right-radius: 18px; }")
        fl = QHBoxLayout(foot)
        fl.setContentsMargins(18, 14, 18, 14)
        fl.setSpacing(12)
        self.sel_label = QLabel()
        self.sel_label.setTextFormat(Qt.RichText)
        self.sel_label.setStyleSheet(f"color: {C['soft']}; font-size: 13px; border: 0;")
        fl.addWidget(self.sel_label, 1)
        self.shrink_sel = w.button("Shrink selected videos", "outline", self.shrink_selected)
        self.shrink_sel.setMinimumHeight(40)
        self.recycle_sel = w.button("Move to Recycle Bin", "primary", self.recycle_selected)
        self.recycle_sel.setMinimumHeight(40)
        fl.addWidget(self.shrink_sel)
        fl.addWidget(self.recycle_sel)
        ll.addWidget(foot)
        body.addWidget(lst, 3)

        aside, al = w.card(pad=(20, 20, 20, 20), spacing=16)
        aside.setMinimumWidth(320)
        aside.setMaximumWidth(400)
        self.tile = w.FileTile()
        self.d_name = w.styled("", 15, 700, wrap=True)
        self.d_kind = w.styled("", 12, 500, C["muted"])
        nb, _ = w.vbox(self.d_name, self.d_kind, spacing=2)
        r, _ = w.hbox(self.tile, nb, spacing=12, stretch_at=1)
        al.addWidget(r)
        self.d_size = QLabel()
        self.d_size.setTextFormat(Qt.RichText)
        al.addWidget(self.d_size)
        al.addWidget(w.label("WHERE IT LIVES", "eyebrow"))
        self.crumbs = QVBoxLayout()
        self.crumbs.setSpacing(4)
        al.addLayout(self.crumbs)
        self.explore = w.button("Show in File Explorer", "small", self.show_in_explorer)
        al.addWidget(self.explore, 0, Qt.AlignLeft)
        self.share_lb = w.styled("", 12, 700, mono=True)
        sh, _ = w.hbox(w.styled("Share of its folder", 12, 500, C["soft"]), None, self.share_lb)
        al.addWidget(sh)
        self.share_bar = w.Bar([], height=8, gap=0)
        al.addWidget(self.share_bar)

        self.shrink_box, sl = w.card("violetBox", pad=(14, 14, 14, 14), spacing=10)
        self.save_lb = w.styled("", 13, 700, C["green_t"])
        h, _ = w.hbox(w.styled("Shrink with VidShrink", 13, 700), None, self.save_lb)
        sl.addWidget(h)
        self.from_lb = w.styled("", 12, 500, mono=True)
        self.to_lb = w.styled("", 12, 500, C["lav"], mono=True)
        self.est_bar = w.Bar([], height=6, gap=0)
        h, _ = w.hbox(self.from_lb, self.est_bar, self.to_lb, spacing=8, stretch_at=1)
        sl.addWidget(h)
        self.shrink_one = w.button("Shrink this video", "primary", self.shrink_this)
        self.shrink_one.setMinimumHeight(42)
        sl.addWidget(self.shrink_one)
        al.addWidget(self.shrink_box)
        self.locked_box = w.styled("", 13, 500, C["soft"], wrap=True)
        self.locked_box.setTextFormat(Qt.RichText)
        self.locked_box.setStyleSheet(f"background: {C['track']}; border-radius: 14px; padding: 14px; "
                                      f"color: {C['soft']}; font-size: 13px;")
        al.addWidget(self.locked_box)
        self.net_note = w.styled("Network drive: there's no Recycle Bin here, so deleting is permanent.", 12, 500,
                                 C["amber"], wrap=True)
        al.addWidget(self.net_note)
        self.del_row, dl = w.hbox(spacing=8)
        self.recycle_one = w.button("Move to Recycle Bin", "ghost", self.recycle_this)
        self.delete_one = w.button("Delete for good…", "danger", self.delete_this)
        for b in (self.recycle_one, self.delete_one):
            b.setMinimumHeight(42)
            dl.addWidget(b, 1)
        al.addWidget(self.del_row)
        self.keep_btn = w.button("Keep it: stop suggesting this file", "link", self.keep_this)
        al.addWidget(self.keep_btn)
        al.addStretch(1)
        self.aside = aside
        body.addWidget(aside, 0)
        outer.addLayout(body, 1)
        state.bridge.folder_share.connect(self.on_share)

    # -- data ------------------------------------------------------------------
    def set_threshold(self, v):
        self.state.settings.set("threshold_gb", v)
        self.state.bridge.changed.emit()

    def refresh(self):
        st = self.state
        lim = st.settings.get("threshold_gb", 2)
        b = self.seg_group.button(lim)
        if b:
            b.setChecked(True)
        else:
            for x in self.seg_group.buttons():
                x.setChecked(False)
        files = st.over_threshold()
        paths = {f["path"] for f in files}
        self.checked &= paths
        if self.sel not in paths:
            self.sel = files[0]["path"] if files else None
        tot = sum(f["size"] for f in files)
        self.sub.setText(f"<b style='color:{C['text']}'>{len(files)} files</b> over {lim} GB · "
                         f"<b style='color:{C['text']}; font-family:{w.MONO}'>{ds.gb(tot)} GB</b> on all drives")
        clear(self.rows)
        biggest = files[0]["size"] if files else 1
        for i, f in enumerate(files[:400]):
            row = FileRow(f, f["path"] in self.checked, f["path"] == self.sel, self.on_check)
            row.setStyleSheet(
                f"QFrame#row {{ background: transparent; border: 0; border-bottom: 1px solid #1C2046; }}"
                f"QFrame#row:hover {{ background: {C['hover']}; }}"
                f"QFrame#rowSel {{ background: {C['sel_bg']}; border: 0; border-left: 3px solid {C['violet']}; "
                f"border-bottom: 1px solid #1C2046; }}")
            row.bar.set_segments([(f["size"], ds.KINDS[f["kind"]][1])], total=biggest)
            row.bar.replay(min(i, 10) * 0.04)
            row.clicked.connect(lambda p=f["path"]: self.select(p))
            self.rows.addWidget(row)
        if not files:
            msg = w.label("No files over the limit. Run a scan, or pick a smaller limit.", "muted")
            msg.setContentsMargins(18, 18, 18, 18)
            self.rows.addWidget(msg)
        self.rows.addStretch(1)
        self.update_footer()
        self.show_detail()

    def file(self, path):
        return next((f for f in self.state.large_files() if f["path"] == path), None)

    def on_check(self, f, on):
        (self.checked.add if on else self.checked.discard)(f["path"])
        self.update_footer()

    def update_footer(self):
        files = [self.file(p) for p in self.checked]
        files = [f for f in files if f]
        size = sum(f["size"] for f in files)
        self.sel_label.setText(f"<b style='color:{C['text']}'>{len(files)} selected</b> · {ds.gb(size)} GB")
        self.recycle_sel.setEnabled(bool(files))
        self.shrink_sel.setEnabled(any(f["kind"] == "video" for f in files))

    def select(self, path):
        self.sel = path
        for i in range(self.rows.count()):
            row = self.rows.itemAt(i).widget()
            if isinstance(row, FileRow):
                row.setObjectName("rowSel" if row.f["path"] == path else "row")
                row.style().unpolish(row)
                row.style().polish(row)
        self.show_detail()

    def show_detail(self):
        f = self.file(self.sel) if self.sel else None
        self.aside.setVisible(bool(f))
        if not f:
            return
        col = ds.KINDS[f["kind"]][1]
        self.tile.set_color(col)
        self.d_name.setText(f["name"])
        self.d_kind.setText(f"{ds.KINDS[f['kind']][0]} · changed {ds.fmt_ago(f['mtime'])}")
        mono = f"font-family:'{w.MONO}';"
        self.d_size.setText(f"<span style=\"{mono} font-size:40px; font-weight:800;\">{ds.gb(f['size'])}</span>"
                            f"<span style=\"{mono} font-size:18px; color:{C['muted']};\"> GB</span>")
        clear(self.crumbs)
        parts = [p for p in os.path.dirname(f["path"]).split(os.sep) if p]
        if os.name == "nt" and parts:
            parts[0] += "\\"
        for i, p in enumerate(parts + [f["name"]]):
            last = i == len(parts)
            lb = w.styled(f"└ {p}" if i else p, 12, 700 if last else 500,
                          "#FFFFFF" if last else (C["cyan_t"] if i == len(parts) - 1 else C["soft"]), mono=True)
            lb.setContentsMargins(i * 12, 0, 0, 0)
            self.crumbs.addWidget(lb)
        self.share_lb.setText("…")
        self.share_bar.set_segments([], total=1)
        path = f["path"]
        threading.Thread(target=self._share, args=(path, f["size"]), daemon=True).start()
        video = f["kind"] == "video" and not f["locked"]
        self.shrink_box.setVisible(video)
        if video:
            pct = self.state.settings.get("shrink_percent", 40) / 100
            self.save_lb.setText(f"save ~{ds.gb(f['size'] * (1 - pct))} GB")
            self.from_lb.setText(f"{ds.gb(f['size'])} GB")
            self.to_lb.setText(f"{ds.gb(f['size'] * pct)} GB")
            self.est_bar.set_segments([(pct, C["violet"])], total=1)
        self.locked_box.setVisible(bool(f["locked"]))
        if f["locked"]:
            hint = ds.SYSTEM_HINTS.get(f["name"].lower(), "DriveSift won't remove it.")
            self.locked_box.setText(f"<b style='color:{C['text']}'>{f['locked']}</b> {hint}")
        net = self.state.is_network(f["path"])
        self.del_row.setVisible(not f["locked"])
        self.recycle_one.setVisible(not net)
        self.net_note.setVisible(net and not f["locked"])
        self.keep_btn.setVisible(not f["locked"])

    def _share(self, path, size):
        folder, total, n = os.path.dirname(path), 0, 0
        try:
            with os.scandir(folder) as it:
                for e in it:
                    if n > 20000:
                        break
                    n += 1
                    try:
                        if e.is_file(follow_symlinks=False):
                            total += e.stat(follow_symlinks=False).st_size
                    except OSError:
                        pass
        except OSError:
            pass
        self.state.bridge.folder_share.emit(path, size / total if total else 1.0)

    def on_share(self, path, frac):
        if path != self.sel:
            return
        f = self.file(path)
        self.share_lb.setText(f"{frac * 100:.0f}%")
        self.share_bar.set_segments([(frac, ds.KINDS[f["kind"]][1] if f else C["cyan"])], total=1)

    # -- actions ---------------------------------------------------------------
    def show_in_explorer(self):
        if self.sel:
            ds.show_in_explorer(self.sel)

    def _recycle(self, paths):
        files = [self.file(p) for p in paths]
        files = [f for f in files if f and not f["locked"]]
        if not files:
            return
        gone = remove_paths(self, self.state, [(f["path"], f["size"]) for f in files])
        self.checked -= set(gone)

    def keep_this(self):
        if self.sel:
            self.state.keep([self.sel])
            self.checked.discard(self.sel)
            self.state.bridge.changed.emit()

    def recycle_selected(self):
        self._recycle(list(self.checked))

    def recycle_this(self):
        if self.sel:
            self._recycle([self.sel])

    def delete_this(self):
        f = self.file(self.sel) if self.sel else None
        if not f or f["locked"]:
            return
        if not ask(self, "Delete for good",
                   f"Delete {f['name']} ({ds.fmt_size(f['size'])}) permanently?\n\n"
                   "It will NOT go to the Recycle Bin and can't be undone.",
                   "Delete for good", "Keep it", danger=True):
            return
        try:
            ds.delete_permanently(f["path"])
        except (OSError, PermissionError) as e:
            tell(self, "Not deleted", str(e))
            return
        if self.state.settings.get("keep_log", True):
            ds.log_removal("deleted", f["path"], f["size"])
        self.state.forget([f["path"]], {f["path"]: f["size"]})

    def _queue(self, paths):
        q = self.state.queue
        for p in paths:
            if p not in q:
                q.append(p)
        self.go("shrink")

    def shrink_selected(self):
        self._queue([p for p in self.checked if (self.file(p) or {}).get("kind") == "video"])

    def shrink_this(self):
        if self.sel:
            self._queue([self.sel])



# ----------------------------------------------------------------------------
# Review a drive: folders, then files; mark Keep or Delete; Apply
# ----------------------------------------------------------------------------

FOLDER_TILES = ["#3B2F8F", "#24485A", "#4A3F8F", "#2A2F5E", "#1E4D6B", "#352A6E"]


def list_folder(folder, dirs, limit=400):
    """The folder's sub-folders and files with sizes, biggest first. Sub-folder sizes come from the last
    scan when it knows them, otherwise they're added up now (never following links or junctions)."""
    items = []
    try:
        it = os.scandir(folder)
    except OSError:
        return items
    with it:
        for e in it:
            try:
                st = e.stat(follow_symlinks=False)
                if e.is_symlink() or getattr(st, "st_file_attributes", 0) & ds.FILE_ATTRIBUTE_REPARSE_POINT:
                    continue
                if e.is_dir(follow_symlinks=False):
                    if e.name.lower() in ds.SKIP_DIRS:
                        continue
                    key = os.path.normpath(e.path)
                    size = dirs.get(key)
                    if size is None:
                        size = sum(stt.st_size for _, stt in ds._walk_files(e.path))
                    items.append(dict(path=e.path, name=e.name, dir=True, size=size, mtime=st.st_mtime, kind="folder"))
                else:
                    items.append(dict(path=e.path, name=e.name, dir=False, size=st.st_size, mtime=st.st_mtime,
                                      kind=ds.file_kind(e.name, e.path.lower())))
            except OSError:
                continue
    items.sort(key=lambda i: -i["size"])
    items = items[:limit]
    for i in items:
        i["locked"] = ds.check_removable_dir(i["path"]) if i["dir"] else ds.check_removable(i["path"])
    return items


class ChoiceToggle(QWidget):
    """Keep | Delete pair for one row."""
    changed = Signal(str)

    def __init__(self, value="", can_delete=True):
        super().__init__()
        lay = QHBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(4)
        self.keep = QPushButton("Keep")
        self.delete = QPushButton("Delete")
        for b, on_col, on_bg in ((self.keep, C["green_t"], "#123A2C"), (self.delete, C["red_t"], "#4A1C24")):
            b.setCheckable(True)
            b.setCursor(Qt.PointingHandCursor)
            b.setFixedSize(68, 32)
            b.setStyleSheet(f"QPushButton {{ min-height: 32px; padding: 0; border-radius: 8px; font-size: 12px; "
                            f"font-weight: 700; background: transparent; border: 1px solid {C['line2']}; "
                            f"color: {C['soft']}; }} QPushButton:hover {{ background: {C['hover']}; }}"
                            f"QPushButton:checked {{ background: {on_bg}; color: {on_col}; border: 1px solid {on_bg}; }}"
                            f"QPushButton:disabled {{ color: {C['faint']}; border-color: {C['track']}; }}")
            lay.addWidget(b)
        self.delete.setEnabled(can_delete)
        self.keep.setChecked(value == "keep")
        self.delete.setChecked(value == "delete")
        self.keep.clicked.connect(lambda on: self._pick("keep" if on else ""))
        self.delete.clicked.connect(lambda on: self._pick("delete" if on else ""))

    def _pick(self, v):
        self.keep.setChecked(v == "keep")
        self.delete.setChecked(v == "delete")
        self.changed.emit(v)


class ReviewRow(w.ClickableRow):
    def __init__(self, item, choice, biggest):
        super().__init__()
        self.item = item
        self.setObjectName("rrow")
        self.setCursor(Qt.PointingHandCursor if item["dir"] else Qt.ArrowCursor)
        self.setStyleSheet(f"QFrame#rrow {{ background: transparent; border: 0; border-bottom: 1px solid #1C2046; }}"
                           f"QFrame#rrow:hover {{ background: {C['hover']}; }}")
        lay = QHBoxLayout(self)
        lay.setContentsMargins(18, 9, 18, 9)
        lay.setSpacing(12)
        ic = QLabel()
        col = C["lav"] if item["dir"] else ds.KINDS[item["kind"]][1]
        ic.setPixmap(w.svg_icon("folder" if item["dir"] else "file", col, 20))
        ic.setFixedWidth(22)
        lay.addWidget(ic)
        name = w.styled(item["name"], 14, 700 if item["dir"] else 600, elide=True)
        sub = ("Folder · open to see inside" if item["dir"] else
               f"{ds.KINDS[item['kind']][0]} · changed {ds.fmt_ago(item['mtime'])}")
        if item["locked"]:
            sub = "Protected · " + item["locked"].rstrip(".")
        nb, _ = w.vbox(name, w.styled(sub, 12, 500, C["muted"], elide=True), spacing=2)
        lay.addWidget(nb, 1)
        size = w.styled(ds.fmt_size(item["size"]), 13, 700, mono=True)
        bar = w.Bar([], height=6, gap=0)
        bar.set_segments([(max(item["size"], 1), col)], total=max(biggest, 1))
        sb, _ = w.vbox(size, bar, spacing=5)
        sb.setFixedWidth(150)
        lay.addWidget(sb)
        self.toggle = ChoiceToggle(choice, can_delete=not item["locked"])
        lay.addWidget(self.toggle)


class ReviewPage(QWidget):
    def __init__(self, state, go):
        super().__init__()
        self.state, self.go = state, go
        self.root = None
        self.folder = None
        self.choices = {}  # path -> dict(choice, size, name, dir)
        self.items = []
        self.loading = False
        outer = QVBoxLayout(self)
        outer.setContentsMargins(36, 22, 36, 24)
        outer.setSpacing(16)
        head, _, self.sub = header("Review a drive", "Mark what stays and what goes. Nothing is removed until you "
                                                     "press Apply.")
        outer.addWidget(head)
        self.drive_row = QHBoxLayout()
        self.drive_row.setSpacing(8)
        outer.addLayout(self.drive_row)
        self.drive_group = QButtonGroup(self)
        self.drive_group.setExclusive(True)

        body = QHBoxLayout()
        body.setSpacing(16)
        main = QFrame()
        main.setObjectName("card")
        ml = QVBoxLayout(main)
        ml.setContentsMargins(0, 0, 0, 0)
        ml.setSpacing(0)
        top = QWidget()
        tl = QVBoxLayout(top)
        tl.setContentsMargins(18, 14, 18, 14)
        tl.setSpacing(12)
        crumb_row = QHBoxLayout()
        crumb_row.setSpacing(6)
        self.up_btn = w.button("", "small", self.go_up)
        self.up_btn.setIcon(QIcon(w.svg_icon("up", C["text"], 16)))
        self.up_btn.setFixedWidth(40)
        self.up_btn.setAccessibleName("Up one folder")
        crumb_row.addWidget(self.up_btn)
        self.crumbs = QHBoxLayout()
        self.crumbs.setSpacing(2)
        crumb_row.addLayout(self.crumbs, 1)
        self.folder_total = w.styled("", 13, 700, C["soft"], mono=True)
        crumb_row.addWidget(self.folder_total)
        tl.addLayout(crumb_row)
        self.treemap = w.Treemap()
        self.treemap.setFixedHeight(170)
        self.treemap.picked.connect(self.open_folder)
        tl.addWidget(self.treemap)
        ml.addWidget(top)
        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QFrame.NoFrame)
        self.scroll.setStyleSheet(f"QScrollArea, QScrollArea > QWidget > QWidget {{ background: {C['panel']}; "
                                  "border-bottom-left-radius: 18px; border-bottom-right-radius: 18px; }")
        inner = QWidget()
        self.rows = QVBoxLayout(inner)
        self.rows.setContentsMargins(0, 0, 0, 0)
        self.rows.setSpacing(0)
        self.scroll.setWidget(inner)
        line = QFrame()
        line.setFixedHeight(1)
        line.setStyleSheet(f"background: {C['line']};")
        ml.addWidget(line)
        ml.addWidget(self.scroll, 1)
        body.addWidget(main, 3)

        aside, al = w.card(pad=(20, 20, 20, 20), spacing=14)
        aside.setMinimumWidth(320)
        aside.setMaximumWidth(380)
        al.addWidget(w.label("YOUR CHOICES", "eyebrow"))
        self.free_lb = QLabel()
        self.free_lb.setTextFormat(Qt.RichText)
        al.addWidget(self.free_lb)
        self.free_sub = w.styled("", 12, 500, C["muted"], wrap=True)
        al.addWidget(self.free_sub)
        self.usage = w.Bar([], height=12, gap=2)
        al.addWidget(self.usage)
        leg, _ = w.hbox(w.Swatch(C["violet"]), w.styled("stays", 12, 500, C["soft"]), 14,
                        w.Swatch(C["pink"]), w.styled("to delete", 12, 500, C["soft"]), 14,
                        w.Swatch(C["track"]), w.styled("free", 12, 500, C["soft"]), None, spacing=6)
        al.addWidget(leg)
        self.del_title = w.styled("", 13, 700, C["red_t"])
        al.addWidget(self.del_title)
        self.del_list = QVBoxLayout()
        self.del_list.setSpacing(6)
        al.addLayout(self.del_list)
        self.keep_title = w.styled("", 13, 700, C["green_t"])
        al.addWidget(self.keep_title)
        self.net_warn = w.styled("", 12, 500, C["amber"], wrap=True)
        al.addWidget(self.net_warn)
        al.addStretch(1)
        al.addWidget(w.styled("Kept items stop showing up in Large files. Deleting uses the Recycle Bin on this PC; "
                              "network drives have none, so deleting there is permanent.", 12, 500, C["muted"],
                              wrap=True))
        self.apply_btn = w.button("Apply", "primary", self.apply)
        self.apply_btn.setMinimumHeight(48)
        al.addWidget(self.apply_btn)
        self.clear_btn = w.button("Clear choices", "link", self.clear_choices)
        al.addWidget(self.clear_btn, 0, Qt.AlignHCenter)
        body.addWidget(aside, 0)
        outer.addLayout(body, 1)
        state.bridge.review_listed.connect(self.on_listed)

    # -- drive & folder --------------------------------------------------------
    def refresh(self):
        st = self.state
        clear(self.drive_row)
        for b in self.drive_group.buttons():
            self.drive_group.removeButton(b)
        if self.root and not st.drive_by_root(self.root):
            self.root = None
        for d in st.drives:
            b = QPushButton(ds.drive_name(d))
            b.setObjectName("seg")
            b.setCheckable(True)
            b.setCursor(Qt.PointingHandCursor)
            b.setStyleSheet(f"QPushButton#seg {{ background: {C['panel']}; border: 1px solid {C['line']}; "
                            f"min-height: 40px; padding: 0 14px; }} QPushButton#seg:checked {{ background: "
                            f"{C['accent']}; border-color: {C['accent']}; color: white; }}")
            if d.get("network"):
                b.setIcon(QIcon(w.svg_icon("network", C["soft"], 16)))
            b.setEnabled(d.get("online", True))
            b.clicked.connect(lambda _=False, r=d["root"]: self.pick_drive(r))
            self.drive_group.addButton(b)
            self.drive_row.addWidget(b)
            if d["root"] == self.root:
                b.setChecked(True)
        self.drive_row.addStretch(1)
        if not self.root:
            first = next((d for d in st.drives if d["root"] in st.scan), None) or \
                next((d for d in st.drives if d.get("online", True)), None)
            if first:
                self.pick_drive(first["root"])
                return
        self.load()
        self.update_summary()

    def pick_drive(self, root):
        if root != self.root:
            self.root = root
            self.folder = root
        for b in self.drive_group.buttons():
            b.setChecked(b.text() == ds.drive_name(self.state.drive_by_root(root)))
        self.load()
        self.update_summary()

    def open_folder(self, path):
        self.folder = path
        self.load()

    def go_up(self):
        if self.folder and os.path.normpath(self.folder) != os.path.normpath(self.root):
            self.folder = os.path.dirname(os.path.normpath(self.folder))
            self.load()

    def load(self):
        st = self.state
        clear(self.rows)
        self.draw_crumbs()
        if not self.root:
            self.rows.addWidget(self._empty("No drives found."))
            return
        res = st.scan.get(self.root)
        if not res:
            box, bl = w.vbox(spacing=12, margins=(18, 24, 18, 24))
            bl.addWidget(w.styled("This drive hasn't been scanned yet.", 15, 700))
            bl.addWidget(w.styled("A scan adds up every folder once, so browsing it here is instant.", 13, 500,
                                  C["muted"], wrap=True))
            bl.addWidget(w.button("Scan this drive", "primary", lambda: self.go("scan", roots=[self.root],
                                                                                   back="review")), 0, Qt.AlignLeft)
            self.rows.addWidget(box)
            self.rows.addStretch(1)
            self.treemap.set_items([])
            self.folder_total.setText("")
            return
        self.loading = True
        self.rows.addWidget(self._empty("Reading folder…"))
        folder, dirs = self.folder, res.get("dirs", {})

        def work():
            try:
                items = list_folder(folder, dirs)
            except Exception as e:  # noqa: BLE001 - shown on screen instead of a stuck "Reading folder…"
                import traceback
                traceback.print_exc()
                items = [dict(error=f"{type(e).__name__}: {e}")]
            st.bridge.review_listed.emit(folder, items)
        threading.Thread(target=work, daemon=True).start()

    def _empty(self, text):
        lb = w.styled(text, 13, 500, C["muted"], wrap=True)
        lb.setContentsMargins(18, 18, 18, 18)
        return lb

    def draw_crumbs(self):
        clear(self.crumbs)
        if not self.folder:
            return
        root = os.path.normpath(self.root)
        rel = os.path.relpath(os.path.normpath(self.folder), root) if self.folder != self.root else "."
        parts = [] if rel == "." else rel.split(os.sep)
        trail = [(ds.drive_name(self.state.drive_by_root(self.root)), root)]
        acc = root
        for p in parts:
            acc = os.path.join(acc, p)
            trail.append((p, acc))
        for i, (name, path) in enumerate(trail):
            last = i == len(trail) - 1
            b = QPushButton(name)
            b.setCursor(Qt.PointingHandCursor)
            b.setStyleSheet(f"QPushButton {{ background: transparent; border: 0; min-height: 28px; padding: 0 4px; "
                            f"font-size: 13px; font-weight: {800 if last else 600}; "
                            f"color: {C['text'] if last else C['lav']}; }}"
                            f"QPushButton:hover {{ color: {C['text']}; }}")
            b.clicked.connect(lambda _=False, p=path: self.open_folder(p))
            self.crumbs.addWidget(b)
            if not last:
                self.crumbs.addWidget(w.styled("›", 13, 700, C["faint"]))
        self.crumbs.addStretch(1)
        self.up_btn.setEnabled(len(trail) > 1)

    def on_listed(self, folder, items):
        if folder != self.folder:
            return
        self.loading = False
        if items and "error" in items[0]:
            self.items = []
            clear(self.rows)
            self.rows.addWidget(self._empty(f"Couldn't read this folder ({items[0]['error']})."))
            self.rows.addStretch(1)
            self.list_error = items[0]["error"]
            return
        self.list_error = ""
        self.items = items
        kept = self.state.kept()
        for it in items:  # show existing Keep marks
            if it["path"] not in self.choices and self.state.is_kept(it["path"], kept):
                self.choices[it["path"]] = dict(choice="keep", size=it["size"], name=it["name"], dir=it["dir"],
                                                saved=True)
        clear(self.rows)
        total = sum(i["size"] for i in items)
        self.folder_total.setText(ds.fmt_size(total))
        biggest = items[0]["size"] if items else 1
        tiles = []
        fi = 0
        for it in items[:12]:
            if it["dir"]:
                col = FOLDER_TILES[fi % len(FOLDER_TILES)]
                fi += 1
            else:
                col = ds.KINDS[it["kind"]][2]
            tiles.append((it["name"], it["size"], col, it["path"] if it["dir"] else ""))
        self.treemap.set_items(tiles)
        for it in items:
            ch = self.choices.get(it["path"], {}).get("choice", "")
            row = ReviewRow(it, ch, biggest)
            row.toggle.changed.connect(lambda v, it=it: self.set_choice(it, v))
            if it["dir"]:
                row.clicked.connect(lambda p=it["path"]: self.open_folder(p))
            self.rows.addWidget(row)
        if not items:
            self.rows.addWidget(self._empty("This folder is empty, or DriveSift isn't allowed to read it."))
        self.rows.addStretch(1)

    # -- choices ---------------------------------------------------------------
    def set_choice(self, it, v):
        if v:
            self.choices[it["path"]] = dict(choice=v, size=it["size"], name=it["name"], dir=it["dir"])
        else:
            old = self.choices.pop(it["path"], None)
            if old and old.get("saved"):
                self.state.unkeep([it["path"]])
                self.state.bridge.changed.emit()
        self.update_summary()

    def clear_choices(self):
        self.choices = {p: c for p, c in self.choices.items() if c.get("saved")}
        self.load()
        self.update_summary()

    def _effective_deletes(self):
        """Deleting a folder already covers anything chosen inside it."""
        dels = {p: c for p, c in self.choices.items() if c["choice"] == "delete"}
        out = {}
        for p, c in dels.items():
            q = os.path.normcase(p)
            if not any(q != os.path.normcase(o) and q.startswith(os.path.normcase(o).rstrip("\\/") + os.sep)
                       for o in dels):
                out[p] = c
        return out

    def update_summary(self):
        dels = self._effective_deletes()
        keeps = [p for p, c in self.choices.items() if c["choice"] == "keep" and not c.get("saved")]
        saved = [p for p, c in self.choices.items() if c.get("saved")]
        free = sum(c["size"] for c in dels.values())
        mono = f"font-family:'{w.MONO}';"
        self.free_lb.setText(f"<span style=\"{mono} font-size:40px; font-weight:800;\">{ds.gb(free)}</span>"
                             f"<span style=\"{mono} font-size:18px; color:{C['muted']};\"> GB</span>")
        d = self.state.drive_by_root(self.root) if self.root else None
        if d and d.get("total"):
            after = max(d["used"] - free, 0)
            self.free_sub.setText(f"freed on {ds.drive_name(d)} · {ds.fmt_size(d['used'])} used now, "
                                  f"{ds.fmt_size(after)} after")
            self.usage.set_segments([(after, C["violet"]), (free, C["pink"]), (d["total"] - d["used"], C["track"])],
                                    total=d["total"], animate=False)
        else:
            self.free_sub.setText("will be freed")
            self.usage.set_segments([], total=1, animate=False)
        clear(self.del_list)
        self.del_title.setText(f"Delete · {len(dels)}" if dels else "Nothing marked to delete yet")
        self.del_title.setStyleSheet(f"color: {C['red_t'] if dels else C['muted']};")
        for p, c in sorted(dels.items(), key=lambda x: -x[1]["size"])[:6]:
            r, _ = w.hbox(w.styled(("▸ " if c["dir"] else "") + c["name"], 12, 500, C["soft"], elide=True),
                          w.styled(ds.fmt_size(c["size"]), 12, 700, mono=True), spacing=8, stretch_at=0)
            self.del_list.addWidget(r)
        if len(dels) > 6:
            self.del_list.addWidget(w.styled(f"and {len(dels) - 6} more", 12, 500, C["muted"]))
        self.keep_title.setText(f"Keep · {len(keeps)} new" + (f", {len(saved)} kept before" if saved else "")
                                if keeps or saved else "")
        net = [p for p in dels if self.state.is_network(p)]
        self.net_warn.setText(f"{len(net)} of the items to delete are on a network drive and will be deleted for "
                              "good." if net else "")
        self.net_warn.setVisible(bool(net))
        n = len(dels) + len(keeps)
        self.apply_btn.setEnabled(bool(n))
        parts = []
        if dels:
            parts.append(f"delete {len(dels)} ({ds.fmt_size(free)})")
        if keeps:
            parts.append(f"keep {len(keeps)}")
        self.apply_btn.setText("Apply: " + ", ".join(parts) if parts else "Apply")

    def apply(self):
        dels = self._effective_deletes()
        keeps = [p for p, c in self.choices.items() if c["choice"] == "keep" and not c.get("saved")]
        if keeps:
            self.state.keep(keeps)
            for p in keeps:
                self.choices[p]["saved"] = True
        gone = []
        if dels:
            gone = remove_paths(self, self.state, [(p, c["size"]) for p, c in dels.items()])
            for p in gone:
                self.choices.pop(p, None)
        self.state.bridge.changed.emit()
        self.load()
        self.update_summary()
        if keeps and not dels:
            tell(self, "Review", f"Kept {len(keeps)} item{'s' if len(keeps) != 1 else ''}. They won't be suggested "
                                 "again.")

# ----------------------------------------------------------------------------
# Shrink
# ----------------------------------------------------------------------------

class SqueezeBar(w.Animated):
    """The 'After' bar: starts full and squeezes down to the new size."""
    duration = 1.8

    def __init__(self):
        super().__init__()
        self.frac = 0.4
        self.setFixedHeight(22)

    def set_frac(self, f):
        self.frac = f
        self.replay()

    def paintEvent(self, e):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        r = QRectF(self.rect())
        bg = QPainterPath()
        bg.addRoundedRect(r, 6, 6)
        p.fillPath(bg, QColor(C["track"]))
        t = 1 if w.NO_MOTION else self.progress()
        f = 1 + (self.frac - 1) * t
        fg = QPainterPath()
        fg.addRoundedRect(QRectF(0, 0, r.width() * f, r.height()), 6, 6)
        p.fillPath(fg, QColor(C["violet"]))


class BudgetButton(QPushButton):
    def __init__(self, key):
        super().__init__()
        b = se.BUDGETS[key]
        self.key = key
        self.setObjectName("budget")
        self.setCheckable(True)
        self.setCursor(Qt.PointingHandCursor)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(12, 10, 12, 10)
        lay.setSpacing(3)
        for text, px, wt, col in ((b["label"], 13, 700, C["text"]), (b["note"], 11, 500, C["muted"])):
            lb = w.styled(text, px, wt, col, wrap=True)
            lb.setAttribute(Qt.WA_TransparentForMouseEvents)
            lay.addWidget(lb)
        self.setMinimumHeight(62)


class ShrinkPage(QWidget):
    def __init__(self, state, go):
        super().__init__()
        self.state, self.go = state, go
        self.items = []  # (path, state, note, fraction)
        self.started = 0
        self.cpu = SystemCpu()
        s = state.settings
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        page, lay = scroll_page()
        outer.addWidget(page)
        head, _, _ = header("Shrink videos", "Powered by the VidShrink engine · two-pass H.264 / H.265 · FFmpeg")
        self.engine_dot = w.Dot(C["cyan"], 7)
        self.engine_text = w.styled("", 12, 700, C["cyan_t"])
        chip, cl = w.hbox(self.engine_dot, self.engine_text, spacing=8, margins=(12, 0, 12, 0))
        chip.setFixedHeight(32)
        chip.setStyleSheet("background: #11384A; border-radius: 16px;")
        self.ffmpeg_btn = w.button("Get FFmpeg", "small", self.get_ffmpeg)
        row, _ = w.hbox(head, None, self.ffmpeg_btn, chip, spacing=14, stretch_at=0)
        lay.addWidget(row)

        body = QHBoxLayout()
        body.setSpacing(16)
        left, ll = w.card(pad=(22, 22, 22, 22), spacing=20)
        self.first_name = w.label("", "eyebrow")
        ll.addWidget(self.first_name)
        grid = QGridLayout()
        grid.setHorizontalSpacing(10)
        grid.setVerticalSpacing(10)
        grid.addWidget(w.styled("Before", 12, 500, C["soft"]), 0, 0)
        before = QFrame()
        before.setFixedHeight(22)
        before.setStyleSheet("background: #155E75; border-radius: 6px;")
        grid.addWidget(before, 0, 1)
        self.before_lb = w.styled("", 12, 700, mono=True)
        self.before_lb.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        grid.addWidget(self.before_lb, 0, 2)
        grid.addWidget(w.styled("After", 12, 500, C["soft"]), 1, 0)
        self.after_bar = SqueezeBar()
        grid.addWidget(self.after_bar, 1, 1)
        self.after_lb = w.styled("", 12, 700, C["lav"], mono=True)
        self.after_lb.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        grid.addWidget(self.after_lb, 1, 2)
        grid.setColumnMinimumWidth(0, 60)
        grid.setColumnMinimumWidth(2, 80)
        grid.setColumnStretch(1, 1)
        ll.addLayout(grid)
        self.saved_lb = w.styled("", 13, 700, C["green_t"])
        ll.addWidget(self.saved_lb)

        self.pct_lb = w.styled("", 13, 500, C["lav"], mono=True)
        h, _ = w.hbox(w.styled("Target size", 13, 700), None, self.pct_lb)
        ll.addWidget(h)
        self.slider = QSlider(Qt.Horizontal)
        self.slider.setRange(10, 90)
        self.slider.setValue(s.get("shrink_percent", 40))
        self.slider.setMinimumHeight(28)
        self.slider.valueChanged.connect(self.on_pct)
        self.slider.sliderReleased.connect(lambda: self.after_bar.replay())
        ll.addWidget(self.slider)
        ll.addWidget(w.styled("Halving a camera video usually looks the same. Below 30%, pick H.265 or lower the "
                              "resolution.", 12, 500, C["muted"], wrap=True))
        combos = QHBoxLayout()
        combos.setSpacing(12)
        self.codec = QComboBox()
        self.codec.addItem("H.265 / HEVC (smaller)", "h265")
        self.codec.addItem("H.264 (plays everywhere)", "h264")
        self.codec.setCurrentIndex(max(0, self.codec.findData(s.get("codec", "h265"))))
        self.codec.currentIndexChanged.connect(lambda: s.set("codec", self.codec.currentData()))
        self.res = QComboBox()
        for text, h_ in (("Keep original", 0), ("1440p", 1440), ("1080p", 1080), ("720p", 720)):
            self.res.addItem(text, h_)
        self.res.currentIndexChanged.connect(lambda: s.set("height", self.res.currentData()))
        for name, cb in (("Codec", self.codec), ("Resolution", self.res)):
            box, _ = w.vbox(w.styled(name, 12, 700, C["soft"]), cb, spacing=6)
            combos.addWidget(box, 1)
        ll.addLayout(combos)
        ll.addWidget(w.styled("How much of your PC to use", 13, 700))
        brow = QHBoxLayout()
        brow.setSpacing(8)
        self.budget_group = QButtonGroup(self)
        for key in ("quiet", "balanced", "full"):
            b = BudgetButton(key)
            self.budget_group.addButton(b)
            b.setChecked(key == s.get("budget", "balanced"))
            b.clicked.connect(lambda _=False, k=key: self.set_budget(k))
            brow.addWidget(b, 1)
        ll.addLayout(brow)
        self.pause_cb = w.Check("Pause while I'm gaming or on battery", s.get("pause_busy", True))
        self.pause_cb.toggled.connect(lambda on: (s.set("pause_busy", on), s.set("pause_battery", on)))
        self.replace_cb = w.Check("Replace the original in its place once the shrunk copy checks out",
                                  s.get("replace_original", True))
        self.replace_cb.setToolTip("The shrunk video takes the original's place and name (as .mp4). On this PC "
                                   "the original goes to the Recycle Bin; on network drives it's deleted for good.")
        self.replace_cb.toggled.connect(lambda on: s.set("replace_original", on))
        ll.addWidget(self.pause_cb)
        ll.addWidget(self.replace_cb)
        self.start_btn = w.button("", "primary", self.start)
        self.start_btn.setMinimumHeight(48)
        self.start_btn.setStyleSheet("font-size: 15px; font-weight: 800;")
        ll.addWidget(self.start_btn)
        body.addWidget(left, 1)

        right = QVBoxLayout()
        right.setSpacing(16)
        lc, lcl = w.card(pad=(20, 18, 20, 18), spacing=12)
        self.load_sub = w.styled("", 12, 500, C["muted"])
        h, _ = w.hbox(w.styled("Live load", 15, 700), None, self.load_sub)
        lcl.addWidget(h)
        self.load = w.LoadBars()
        lcl.addWidget(self.load)
        self.cpu_lb = w.styled("—", 12, 700, mono=True)
        self.gpu_lb = w.styled("—", 12, 700, mono=True)
        self.prio_lb = w.styled("", 12, 700)
        leg, _ = w.hbox(w.Swatch(C["violet"]), w.styled("PC CPU", 12, 500, C["soft"]), self.cpu_lb, 18,
                        w.Swatch(C["pink"]), w.styled("GPU decode", 12, 500, C["soft"]), self.gpu_lb, 18,
                        w.styled("Priority", 12, 500, C["soft"]), self.prio_lb, None, spacing=6)
        lcl.addWidget(leg)
        right.addWidget(lc)
        qc, self.q_lay = w.card(pad=(20, 18, 20, 18), spacing=14)
        self.eta_lb = w.styled("", 12, 500, C["muted"])
        h, _ = w.hbox(w.styled("Queue", 15, 700), None, self.eta_lb)
        self.q_lay.addWidget(h)
        self.q_rows = QVBoxLayout()
        self.q_rows.setSpacing(12)
        self.q_lay.addLayout(self.q_rows)
        self.pause_btn = w.button("Pause", "small", self.toggle_pause)
        self.cancel_btn = w.button("Cancel", "small", self.cancel)
        self.clear_btn = w.button("Clear list", "small", self.clear_queue)
        self.open_vs = w.button("Open in VidShrink", "small", self.open_vidshrink)
        brow2, _ = w.hbox(self.pause_btn, self.cancel_btn, self.clear_btn, self.open_vs, None, spacing=8)
        self.q_lay.addWidget(brow2)
        right.addWidget(qc)
        self.log_lb = w.styled("", 12, 500, C["muted"], wrap=True)
        right.addWidget(self.log_lb)
        right.addStretch(1)
        body.addLayout(right, 1)
        lay.addLayout(body)
        lay.addStretch(1)

        self.timer = QTimer(self)
        self.timer.timeout.connect(self.sample)
        b = state.bridge
        b.shrink_item.connect(self.on_item)
        b.shrink_progress.connect(self.on_progress)
        b.shrink_log.connect(lambda t: self.log_lb.setText(t))
        b.shrink_done.connect(self.on_done)
        b.gpu_found.connect(self.on_gpu)
        b.ffmpeg_progress.connect(self.on_ffmpeg_progress)
        b.ffmpeg_done.connect(self.on_ffmpeg_done)
        self.on_pct(self.slider.value(), replay=False)

    # -- helpers ---------------------------------------------------------------
    def running(self):
        return bool(self.state.job and self.state.job.running())

    def queue_sizes(self):
        return [(p, os.path.getsize(p) if os.path.exists(p) else 0) for p in self.state.queue]

    def on_pct(self, v, replay=True):
        self.state.settings["shrink_percent"] = v
        self.pct_lb.setText(f"{v}% of original")
        self.after_bar.frac = v / 100
        if replay and not self.slider.isSliderDown():
            self.after_bar.replay()
        else:
            self.after_bar.update()
        self.update_numbers()

    def update_numbers(self):
        sizes = self.queue_sizes()
        pct = self.slider.value() / 100
        first = sizes[0][1] if sizes else 0
        self.first_name.setText(os.path.basename(sizes[0][0]).upper() if sizes else
                                "NO VIDEOS QUEUED · PICK SOME IN LARGE FILES")
        self.before_lb.setText(f"{ds.gb(first)} GB")
        self.after_lb.setText(f"{ds.gb(first * pct)} GB")
        self.saved_lb.setText(f"You get back {ds.gb(first * (1 - pct))} GB" if sizes else "")
        total = sum(sz for _, sz in sizes)
        n = len(sizes)
        self.start_btn.setText(f"Shrink {n} video{'s' if n != 1 else ''} · save ~{ds.gb(total * (1 - pct))} GB"
                               if n else "Shrink videos")
        ff, _ = se.find_ffmpeg()
        self.start_btn.setEnabled(bool(n) and not self.running() and bool(ff))
        self.state.settings.save()

    def set_budget(self, key):
        self.state.settings.set("budget", key)
        if self.state.job:
            self.state.job.set_budget(key)
        self.update_load_labels()

    def update_load_labels(self):
        b = se.BUDGETS[self.state.settings.get("budget", "balanced")]
        self.load_sub.setText(f"{b['label']} · {b['cores']} of {se.CORES} threads")
        self.prio_lb.setText({se.IDLE: "Low", se.BELOW_NORMAL: "Below normal", se.NORMAL: "Normal"}[b["prio"]])
        self.gpu_lb.setText("on" if self.state.gpu else ("checking…" if not self.state.gpu_checked else "off"))

    def refresh(self):
        st = self.state
        ff, _ = se.find_ffmpeg()
        self.ffmpeg_btn.setVisible(not ff)
        if ff:
            self.engine_text.setText(f"VidShrink engine {vs.VERSION} ready")
            if not st.gpu_checked:
                st.gpu_checked = True
                threading.Thread(target=lambda: st.bridge.gpu_found.emit(vs.detect_gpu(ff)), daemon=True).start()
        else:
            self.engine_text.setText("FFmpeg needed")
        self.open_vs.setVisible(bool(self.vidshrink_exe()))
        if not self.running():
            self.items = [[p, "wait", "Waiting", 0.0] for p in st.queue]
        self.draw_queue()
        self.update_numbers()
        self.update_load_labels()
        self.after_bar.replay()

    def on_gpu(self, gpu):
        self.state.gpu = gpu
        self.update_load_labels()

    def draw_queue(self):
        clear(self.q_rows)
        chips = {"wait": ("#1C2046", C["soft"]), "work": ("#11384A", C["cyan_t"]),
                 "done": ("#123A2C", C["green_t"]), "fail": ("#4A1C24", C["red_t"])}
        for path, state_, note, frac in self.items:
            size = os.path.getsize(path) if os.path.exists(path) else 0
            name = w.styled(os.path.basename(path) + (f" · {ds.fmt_size(size)}" if state_ == "wait" else ""), 13,
                            700 if state_ == "work" else 500, C["text"] if state_ == "work" else C["soft"],
                            elide=True)
            text = note if state_ != "work" else f"{note} · {frac * 100:.0f}%"
            c = w.chip(text, *chips[state_])
            r, _ = w.hbox(name, c, spacing=10, stretch_at=0)
            if state_ == "work":
                bar = w.Bar([(frac, C["violet"])], height=8, gap=0)
                bar.set_segments([(max(frac, 0.01), C["violet"])], total=1, animate=False)
                bar.set_striped(True)
                box, _ = w.vbox(r, bar, spacing=6)
                self.q_rows.addWidget(box)
            else:
                self.q_rows.addWidget(r)
        if not self.items:
            self.q_rows.addWidget(w.label("Nothing queued. In Large files, select videos and choose Shrink.",
                                          "muted", wrap=True))
        run = self.running()
        self.pause_btn.setVisible(run)
        self.cancel_btn.setVisible(run)
        self.clear_btn.setVisible(not run and bool(self.items))

    # -- actions ---------------------------------------------------------------
    def start(self):
        st = self.state
        if self.running() or not st.queue:
            return
        paths = list(st.queue)
        net = [p for p in paths if st.is_network(p)]
        if net and st.settings.get("replace_original", True):
            if not ask(self, "Network drives",
                       f"{len(net)} of these videos are on a network drive. Network drives have no Recycle Bin, so "
                       "once each shrunk copy checks out (it opens and is the same length), its ORIGINAL IS DELETED "
                       "FOR GOOD and the shrunk copy takes its place and name.\n\nGo ahead?",
                       "Shrink and replace", danger=True):
                return
        self.items = [[p, "wait", "Waiting", 0.0] for p in paths]
        b = st.bridge
        st.job = se.ShrinkJob(paths, st.settings, st.gpu,
                              on_item=lambda i, s_, t: b.shrink_item.emit(i, s_, t),
                              on_progress=lambda i, f: b.shrink_progress.emit(i, f),
                              on_log=lambda t: b.shrink_log.emit(t),
                              on_done=lambda r: b.shrink_done.emit(r))
        self.started = time.monotonic()
        st.job.start()
        self.pause_btn.setText("Pause")
        self.timer.start(1000)
        self.draw_queue()
        self.update_numbers()

    def on_item(self, i, state_, note):
        if i < len(self.items):
            self.items[i][1], self.items[i][2] = state_, note
            if state_ == "work":
                self.item_started = time.monotonic()
            self.draw_queue()

    def on_progress(self, i, frac):
        if i < len(self.items):
            self.items[i][3] = frac
            if self.items[i][1] == "work":
                self.items[i][2] = "Pass 1 of 2" if frac < 0.35 else "Pass 2 of 2"
            n = self.q_rows.count()
            # cheap update: redraw at most twice a second
            now = time.monotonic()
            if now - getattr(self, "_last_draw", 0) > 0.5 or n == 0:
                self._last_draw = now
                self.draw_queue()
                el = now - getattr(self, "item_started", now)
                if frac > 0.02:
                    left = el / frac * (1 - frac)
                    rest = sum(os.path.getsize(p) for p, s_, _, _ in self.items[i + 1:] if os.path.exists(p))
                    cur = os.path.getsize(self.items[i][0]) if os.path.exists(self.items[i][0]) else 1
                    left += el / frac * rest / max(cur, 1)
                    self.eta_lb.setText(f"about {int(left / 60) + 1} min left" if left > 60 else "under a minute left")

    def on_done(self, results):
        self.timer.stop()
        st = self.state
        done = [r for r in results if r["ok"]]
        saved = sum(r["before"] - r["after"] for r in done)
        st.queue = [r["path"] for r in results if not r["ok"] and os.path.exists(r["path"])]
        st._large = None
        recycled = [r["path"] for r in done if not os.path.exists(r["path"])]
        if recycled:
            st.forget(recycled)
        self.eta_lb.setText(f"done · saved {ds.fmt_size(saved)}" if done else "")
        self.draw_queue()
        self.update_numbers()
        st.bridge.changed.emit()

    def sample(self):
        v = self.cpu.sample()
        self.load.push(v)
        self.cpu_lb.setText(f"{v * 100:.0f}%")

    def toggle_pause(self):
        job = self.state.job
        if not job:
            return
        if job.user_paused:
            job.resume()
            self.pause_btn.setText("Pause")
        else:
            job.pause()
            self.pause_btn.setText("Resume")

    def cancel(self):
        if self.state.job and ask(self, "Cancel", "Stop shrinking? The file being worked on is left as it was.",
                                  "Stop", "Keep going"):
            self.state.job.cancel()

    def clear_queue(self):
        self.state.queue = []
        self.items = []
        self.refresh()

    @staticmethod
    def vidshrink_exe():
        p = os.path.join(os.environ.get("LOCALAPPDATA", ""), "Programs", "VidShrink", "VidShrink.exe")
        return p if os.path.isfile(p) else None

    def open_vidshrink(self):
        exe = self.vidshrink_exe()
        if exe:
            os.startfile(exe)  # noqa: S606 - starts the person's own VidShrink install

    def get_ffmpeg(self):
        if not ask(self, "Get FFmpeg",
                   "Shrinking uses FFmpeg, the free video engine VidShrink uses (about 100 MB, one time only).\n\n"
                   "It is downloaded from gyan.dev, the FFmpeg project's recommended Windows build, and saved "
                   "where VidShrink keeps it, so both apps share one copy. Download it now?", "Download"):
            return
        self.ffmpeg_btn.setEnabled(False)
        b = self.state.bridge

        def run():
            try:
                vs.download_ffmpeg(lambda d, t: b.ffmpeg_progress.emit(d, t))
                b.ffmpeg_done.emit("")
            except Exception as e:  # noqa: BLE001
                b.ffmpeg_done.emit(str(e))
        threading.Thread(target=run, daemon=True).start()

    def on_ffmpeg_progress(self, done, total):
        self.engine_text.setText(f"Downloading FFmpeg {done * 100 // total if total else 0}%")

    def on_ffmpeg_done(self, err):
        self.ffmpeg_btn.setEnabled(True)
        if err:
            tell(self, "FFmpeg", f"The download didn't work: {err}")
        self.refresh()


# ----------------------------------------------------------------------------
# Temp cleaner
# ----------------------------------------------------------------------------

class TempPage(QWidget):
    def __init__(self, state, go):
        super().__init__()
        self.state, self.go = state, go
        self.cats = ds.temp_categories()
        self.admin = ds.is_admin()
        self.measuring = False
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        page, lay = scroll_page()
        outer.addWidget(page)
        head, _, _ = header("Temp cleaner", "Leftovers Windows and your apps can rebuild. Files in use are always "
                                           "skipped.")
        self.clean_btn = w.button("Clean", "primary", self.clean)
        self.clean_btn.setMinimumHeight(48)
        self.clean_btn.setStyleSheet("font-size: 15px; font-weight: 800; padding: 0 22px;")
        row, _ = w.hbox(head, None, self.clean_btn, spacing=14, stretch_at=0)
        lay.addWidget(row)

        sm, sml = w.card(pad=(22, 20, 22, 20), spacing=14)
        self.total_lb = QLabel()
        self.total_lb.setTextFormat(Qt.RichText)
        self.count_lb = w.styled("", 13, 500, C["soft"])
        h, _ = w.hbox(self.total_lb, 14, self.count_lb, None)
        sml.addWidget(h)
        self.bar = w.Bar([], height=20, gap=2)
        sml.addWidget(self.bar)
        lay.addWidget(sm)

        body = QHBoxLayout()
        body.setSpacing(16)
        cl = QFrame()
        cl.setObjectName("card")
        cll = QVBoxLayout(cl)
        cll.setContentsMargins(0, 0, 0, 0)
        cll.setSpacing(0)
        self.rows = {}
        unchecked = set(state.settings.get("temp_unchecked", []))
        for i, cat in enumerate(self.cats):
            r = QFrame()
            r.setObjectName("trow")
            last = i == len(self.cats) - 1
            r.setStyleSheet(f"QFrame#trow {{ background: transparent; border: 0; "
                            f"{'' if last else 'border-bottom: 1px solid #1C2046;'} }}"
                            f"QFrame#trow:hover {{ background: {C['hover']}; }}")
            rl = QHBoxLayout(r)
            rl.setContentsMargins(20, 13, 20, 13)
            rl.setSpacing(14)
            needs_admin = cat["admin"] and not self.admin
            cb = w.Check("", cat["key"] not in unchecked and not needs_admin)
            cb.setEnabled(not needs_admin)
            cb.setFixedWidth(24)
            cb.toggled.connect(lambda on, k=cat["key"]: self.toggle(k, on))
            rl.addWidget(cb)
            rl.addWidget(w.Swatch(cat["color"], 12, 12, 4))
            name = w.styled(cat["name"], 14, 700)
            path = w.styled(cat["show"], 12, 500, C["muted"], mono=True, elide=True)
            nb, _ = w.vbox(name, path, spacing=2)
            rl.addWidget(nb, 1)
            tag = "Needs admin" if needs_admin else cat["tag"]
            rl.addWidget(w.chip(tag, *w.TAG_COLORS[tag]), 0, Qt.AlignVCenter)
            size = w.styled("…", 14, 700, mono=True)
            size.setFixedWidth(84)
            size.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
            rl.addWidget(size)
            cll.addWidget(r)
            self.rows[cat["key"]] = (cb, size, needs_admin)
        if not self.admin and any(c["admin"] for c in self.cats):
            note = QFrame()
            note.setStyleSheet(f"background: {C['card']}; border-top: 1px solid {C['line']}; "
                               "border-bottom-left-radius: 18px; border-bottom-right-radius: 18px;")
            nl = QHBoxLayout(note)
            nl.setContentsMargins(20, 12, 20, 12)
            nl.addWidget(w.styled("Windows folders need administrator rights to clean.", 12, 500, C["soft"]), 1)
            nl.addWidget(w.button("Restart as administrator", "small", restart_as_admin))
            cll.addWidget(note)
        body.addWidget(cl, 3)

        aside = QVBoxLayout()
        aside.setSpacing(16)
        hc, hl = w.card(pad=(20, 18, 20, 18), spacing=12)
        hl.addWidget(w.styled("Freed so far", 15, 700))
        self.cols = w.ColumnChart()
        hl.addWidget(self.cols)
        self.hist_lb = w.styled("", 12, 500, C["muted"])
        hl.addWidget(self.hist_lb)
        aside.addWidget(hc)
        rc, rcl = w.card(pad=(20, 18, 20, 18), spacing=12)
        rcl.addWidget(w.styled("Rules", 15, 700))
        self.age = QComboBox()
        for text, d in (("2 days", 2), ("1 week", 7), ("1 month", 30)):
            self.age.addItem(text, d)
        self.age.setCurrentIndex(max(0, self.age.findData(state.settings.get("temp_min_age_days", 2))))
        self.age.currentIndexChanged.connect(self.on_age)
        box, _ = w.vbox(w.styled("Only files older than", 12, 700, C["soft"]), self.age, spacing=6)
        rcl.addWidget(box)
        remind = w.Check("Remind me when temp passes 5 GB", state.settings.get("temp_remind", True))
        remind.toggled.connect(lambda on: state.settings.set("temp_remind", on))
        rcl.addWidget(remind)
        aside.addWidget(rc)
        aside.addStretch(1)
        aside.setContentsMargins(0, 0, 0, 0)
        aw = QWidget()
        aw.setLayout(aside)
        aw.setMinimumWidth(300)
        aw.setMaximumWidth(380)
        body.addWidget(aw, 0)
        lay.addLayout(body)
        lay.addStretch(1)
        state.bridge.temp_measured.connect(self.on_measured)
        state.bridge.temp_cleaned.connect(self.on_cleaned)

    def toggle(self, key, on):
        s = self.state.settings
        un = set(s.get("temp_unchecked", []))
        (un.discard if on else un.add)(key)
        s.set("temp_unchecked", sorted(un))
        self.update_total()

    def on_age(self):
        self.state.settings.set("temp_min_age_days", self.age.currentData())
        self.measure(force=True)

    def refresh(self):
        for key, (cb, size, _) in self.rows.items():
            if key in self.state.temp:
                size.setText(f"{ds.gb(self.state.temp[key][0])} GB")
        self.update_history()
        self.measure()
        self.update_total()

    def measure(self, force=False):
        st = self.state
        if self.measuring or (not force and time.time() - st.temp_at < 60):
            return
        self.measuring = True
        age = st.settings.get("temp_min_age_days", 2)
        cats = list(self.cats)

        def run():
            for cat in cats:
                st.bridge.temp_measured.emit(cat["key"], ds.measure_temp(cat, age))
            st.bridge.temp_measured.emit("", None)
        threading.Thread(target=run, daemon=True).start()

    def on_measured(self, key, val):
        st = self.state
        if not key:
            self.measuring = False
            st.temp_at = time.time()
            st.bridge.changed.emit()
            return
        st.temp[key] = tuple(val)
        cb, size, _ = self.rows[key]
        size.setText(f"{ds.gb(val[0])} GB")
        self.update_total()

    def selected(self):
        return [c for c in self.cats if self.rows[c["key"]][0].isChecked() and not self.rows[c["key"]][2]]

    def update_total(self):
        sel = self.selected()
        tot = sum(self.state.temp.get(c["key"], (0, 0))[0] for c in sel)
        n = sum(self.state.temp.get(c["key"], (0, 0))[1] for c in sel)
        mono = f"font-family:'{w.MONO}';"
        self.total_lb.setText(f"<span style=\"{mono} font-size:40px; font-weight:800;\">{ds.gb(tot)}</span>"
                              f"<span style=\"{mono} font-size:18px; color:{C['muted']};\"> GB</span>")
        self.count_lb.setText(f"selected · {n:,} files")
        self.bar.set_segments([(self.state.temp.get(c["key"], (0, 0))[0], c["color"]) for c in sel],
                              total=tot or 1, animate=False)
        self.clean_btn.setText(f"Clean {ds.gb(tot)} GB")
        self.clean_btn.setEnabled(tot > 0)

    def update_history(self):
        hist = self.state.settings.get("temp_history", {})
        now = time.localtime()
        months = []
        for k in range(4, -1, -1):
            y, m = now.tm_year, now.tm_mon - k
            while m <= 0:
                m += 12
                y -= 1
            key = f"{y}-{m:02d}"
            months.append((time.strftime("%b", (y, m, 1, 0, 0, 0, 0, 1, -1)), hist.get(key, 0)))
        self.cols.set_cols(months)
        total = sum(v for _, v in months)
        self.hist_lb.setText(f"{ds.fmt_size(total)} freed in the last 5 months" if total else
                             "Nothing cleaned yet")

    def clean(self):
        sel = self.selected()
        if not sel:
            return
        tot = sum(self.state.temp.get(c["key"], (0, 0))[0] for c in sel)
        names = "\n".join(f"  • {c['name']}" for c in sel)
        extra = "\n\nThe Recycle Bin is emptied for good." if any(c.get("recycle") for c in sel) else ""
        if not ask(self, "Clean temp files", f"Remove about {ds.fmt_size(tot)} from:\n{names}\n\n"
                   "These files are deleted, not moved to the Recycle Bin. Windows and your apps rebuild them "
                   f"when needed.{extra}", "Clean"):
            return
        self.clean_btn.setEnabled(False)
        self.clean_btn.setText("Cleaning…")
        age = self.state.settings.get("temp_min_age_days", 2)

        def run():
            freed = skipped = 0
            for c in sel:
                f, _, s_ = ds.clean_temp(c, age)
                freed += f
                skipped += s_
            self.state.bridge.temp_cleaned.emit((freed, skipped))
        threading.Thread(target=run, daemon=True).start()

    def on_cleaned(self, res):
        freed, skipped = res
        s = self.state.settings
        hist = dict(s.get("temp_history", {}))
        key = time.strftime("%Y-%m")
        hist[key] = hist.get(key, 0) + freed
        s.set("temp_history", hist)
        if s.get("keep_log", True):
            ds.log_removal("temp-cleaned", "temp & cache", freed)
        self.update_history()
        self.measure(force=True)
        msg = f"Freed {ds.fmt_size(freed)}."
        if skipped:
            msg += f" {skipped:,} files were in use or protected and were left alone."
        tell(self, "Temp cleaner", msg)


def restart_as_admin():
    if os.name != "nt":
        return
    if getattr(sys, "frozen", False):
        exe, args = sys.executable, ""
    else:
        exe = sys.executable.replace("python.exe", "pythonw.exe")
        args = f'"{os.path.abspath(__file__)}"'
    if ctypes.windll.shell32.ShellExecuteW(None, "runas", exe, args, None, 1) > 32:
        QApplication.quit()


# ----------------------------------------------------------------------------
# Settings
# ----------------------------------------------------------------------------

class SettingsPage(QWidget):
    def __init__(self, state, go):
        super().__init__()
        self.state, self.go = state, go
        s = state.settings
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        page, lay = scroll_page()
        outer.addWidget(page)
        head, _, _ = header("Settings", "Saved automatically")
        lay.addWidget(head)
        grid = QGridLayout()
        grid.setSpacing(16)

        a, al = w.card(pad=(20, 20, 20, 20), spacing=14)
        al.addWidget(w.label("What counts as large", "h2"))
        self.limit_lb = w.styled("", 13, 700, C["lav"], mono=True)
        h, _ = w.hbox(w.styled("Flag files bigger than", 13), None, self.limit_lb)
        al.addWidget(h)
        self.limit = QSlider(Qt.Horizontal)
        self.limit.setRange(1, 20)
        self.limit.setValue(s.get("threshold_gb", 2))
        self.limit.setMinimumHeight(28)
        self.limit.valueChanged.connect(self.on_limit)
        al.addWidget(self.limit)
        al.addWidget(w.styled("Drives to scan", 13, 700))
        self.drive_row = QHBoxLayout()
        self.drive_row.setSpacing(8)
        al.addLayout(self.drive_row)
        al.addWidget(w.styled("Never touch these folders", 13, 700))
        self.ex_rows = QVBoxLayout()
        self.ex_rows.setSpacing(6)
        al.addLayout(self.ex_rows)
        al.addWidget(w.button("Add folder…", "small", self.add_folder), 0, Qt.AlignLeft)
        al.addStretch(1)
        grid.addWidget(a, 0, 0, 2, 1)

        b, bl = w.card(pad=(20, 20, 20, 20), spacing=14)
        bl.addWidget(w.label("Performance", "h2"))
        eco = QFrame()
        eco.setStyleSheet("background: #123A2C; border-radius: 12px;")
        el = QHBoxLayout(eco)
        el.setContentsMargins(14, 12, 14, 12)
        el.setSpacing(10)
        el.addWidget(w.Dot(C["green"]))
        el.addWidget(w.styled("Eco mode on: no work and no timers while DriveSift waits", 13, 700, C["green_t"],
                              wrap=True), 1)
        bl.addWidget(eco)
        for key, text in (("low_priority", "Scan at low priority so the PC stays smooth"),
                          ("pause_busy", "Pause scans and shrinking during games and full-screen apps"),
                          ("pause_battery", "Pause shrinking on battery power")):
            cb = w.Check(text, s.get(key, True))
            cb.toggled.connect(lambda on, k=key: s.set(k, on))
            bl.addWidget(cb)
        self.budget = QComboBox()
        for k in ("balanced", "quiet", "full"):
            bb = se.BUDGETS[k]
            self.budget.addItem(f"{bb['label']}: {bb['note']}", k)
        self.budget.setCurrentIndex(max(0, self.budget.findData(s.get("budget", "balanced"))))
        self.budget.currentIndexChanged.connect(lambda: s.set("budget", self.budget.currentData()))
        box, _ = w.vbox(w.styled("Default shrink budget", 12, 700, C["soft"]), self.budget, spacing=6)
        bl.addWidget(box)
        grid.addWidget(b, 0, 1)

        c, cl = w.card(pad=(20, 20, 20, 20), spacing=12)
        cl.addWidget(w.label("Deleting", "h2"))
        cl.addWidget(w.styled("When I delete a large file", 13, 700))
        r1 = QRadioButton("Move it to the Recycle Bin (can undo)")
        r2 = QRadioButton("Delete for good, after asking each time")
        (r1 if s.get("delete_mode", "recycle") == "recycle" else r2).setChecked(True)
        r1.toggled.connect(lambda on: s.set("delete_mode", "recycle" if on else "ask_permanent"))
        cl.addWidget(r1)
        cl.addWidget(r2)
        log = w.Check("Keep a log of everything DriveSift removed", s.get("keep_log", True))
        log.toggled.connect(lambda on: s.set("keep_log", on))
        cl.addWidget(log)
        cl.addWidget(w.button("Open the log", "link", self.open_log), 0, Qt.AlignLeft)
        grid.addWidget(c, 1, 1)

        d, dl = w.card(pad=(20, 20, 20, 20), spacing=10)
        dl.addWidget(w.label("VidShrink engine", "h2"))
        self.vs_version = w.styled(vs.VERSION, 13, 700)
        self.ff_path = w.styled("", 12, 500, mono=True, elide=True)
        self.ff_path.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        self.gpu_lb = w.styled("", 13, 700)
        for name, val in (("Engine version", self.vs_version), ("FFmpeg", self.ff_path), ("Graphics card", self.gpu_lb)):
            r, _ = w.hbox(w.styled(name, 13, 500, C["soft"]), val, spacing=12, stretch_at=1)
            val.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
            dl.addWidget(r)
        self.codec = QComboBox()
        self.codec.addItem("H.265 / HEVC", "h265")
        self.codec.addItem("H.264", "h264")
        self.codec.setCurrentIndex(max(0, self.codec.findData(s.get("codec", "h265"))))
        self.codec.currentIndexChanged.connect(lambda: s.set("codec", self.codec.currentData()))
        box, _ = w.vbox(w.styled("Default codec", 12, 700, C["soft"]), self.codec, spacing=6)
        dl.addWidget(box)
        grid.addWidget(d, 2, 0)

        e, eel = w.card(pad=(20, 20, 20, 20), spacing=10)
        eel.addWidget(w.label("About", "h2"))
        eel.addWidget(w.styled(f"DriveSift {ds.VERSION}. Works offline: it never sends anything anywhere. "
                               "The only download is FFmpeg, and only when you ask for it.", 13, 500, C["soft"],
                               wrap=True))
        eel.addStretch(1)
        grid.addWidget(e, 2, 1)

        n, nl = w.card(pad=(20, 20, 20, 20), spacing=12)
        nh, _ = w.hbox(w.label("Network drives", "h2"), None)
        nl.addWidget(nh)
        nl.addWidget(w.styled("Drives mapped in File Explorer (like Z:) appear by themselves. Add a share's address "
                              "to include one that isn't mapped. DriveSift uses your Windows sign-in for them and "
                              "never asks for or stores passwords.", 13, 500, C["soft"], wrap=True))
        self.share_rows = QVBoxLayout()
        self.share_rows.setSpacing(6)
        nl.addLayout(self.share_rows)
        self.share_in = QLineEdit()
        self.share_in.setPlaceholderText("\\\\NAS\\Media")
        self.share_in.setMinimumHeight(40)
        self.share_in.setStyleSheet(f"QLineEdit {{ border-radius: 10px; border: 1px solid {C['line2']}; "
                                    f"background: {C['bg']}; padding: 0 12px; font-family: '{w.MONO}'; "
                                    "font-size: 13px; }")
        self.share_in.returnPressed.connect(self.add_share)
        add, _ = w.hbox(self.share_in, w.button("Add share", "small", self.add_share), spacing=8, stretch_at=0)
        nl.addWidget(add)
        self.share_msg = w.styled("", 12, 500, C["muted"], wrap=True)
        nl.addWidget(self.share_msg)
        grid.addWidget(n, 3, 0, 1, 2)
        grid.setColumnStretch(0, 1)
        grid.setColumnStretch(1, 1)
        lay.addLayout(grid)
        lay.addStretch(1)
        state.bridge.gpu_found.connect(lambda g: self.refresh())
        state.bridge.share_checked.connect(self.on_share_checked)

    def on_limit(self, v):
        self.limit_lb.setText(f"{v} GB")
        self.state.settings.set("threshold_gb", v)
        self.state.bridge.changed.emit()

    def refresh(self):
        st = self.state
        s = st.settings
        self.limit.blockSignals(True)
        self.limit.setValue(s.get("threshold_gb", 2))
        self.limit.blockSignals(False)
        self.limit_lb.setText(f"{s.get('threshold_gb', 2)} GB")
        clear(self.drive_row)
        chosen = s.get("drives")
        for d in st.drives:
            name = ds.drive_name(d)
            cb = w.Check(name, (chosen is None and not d.get("network")) or (chosen is not None and d["root"] in chosen))
            if d.get("network"):
                cb.setIcon(QIcon(w.svg_icon("network", C["soft"], 16)))
                cb.setToolTip("Network drive. Scanning one reads every folder over the network, which takes longer.")
            cb.setEnabled(d.get("online", True))
            cb.setStyleSheet(f"QCheckBox {{ background: {C['card']}; border: 1px solid {C['line']}; "
                             "border-radius: 10px; padding: 0 12px; min-height: 40px; }")
            cb.toggled.connect(lambda on, r=d["root"]: self.toggle_drive(r, on))
            self.drive_row.addWidget(cb)
        usb = w.Check("USB drives", s.get("include_usb", False))
        usb.setStyleSheet(f"QCheckBox {{ background: {C['card']}; border: 1px solid {C['line']}; "
                          "border-radius: 10px; padding: 0 12px; min-height: 40px; }")
        usb.toggled.connect(self.toggle_usb)
        self.drive_row.addWidget(usb)
        self.drive_row.addStretch(1)
        clear(self.ex_rows)
        builtin = [os.path.join(os.environ.get("SystemRoot", "C:\\Windows"), "WinSxS"),
                   os.environ.get("ProgramFiles", "C:\\Program Files")]
        for p in builtin:
            self.ex_rows.addWidget(self._ex_row(p, None))
        for p in s.get("excluded", []):
            self.ex_rows.addWidget(self._ex_row(p, lambda _=False, p=p: self.remove_folder(p)))
        clear(self.share_rows)
        for d in st.drives:
            if d.get("network"):
                state_txt = ("mapped" if d.get("letter") else "added") + ("" if d.get("online") else " · offline")
                saved = not d.get("letter")
                self.share_rows.addWidget(self._ex_row(
                    f"{ds.drive_name(d)}  ({d.get('unc') or d['root']})" if d.get("letter") else d["root"].rstrip("\\"),
                    (lambda _=False, r=d["root"]: self.remove_share(r)) if saved else None, state_txt))
        if not any(d.get("network") for d in st.drives):
            self.share_rows.addWidget(w.styled("No network drives yet.", 12, 500, C["muted"]))
        ff, _ = se.find_ffmpeg()
        self.ff_path.setText(os.path.dirname(ff) if ff else "not installed yet")
        self.gpu_lb.setText(st.gpu["name"] + " found" if st.gpu else ("not checked yet" if not st.gpu_checked
                                                                      else "none found (CPU only)"))

    def _ex_row(self, path, remove, note="built in"):
        r = QFrame()
        r.setStyleSheet(f"background: {C['card']}; border-radius: 8px;")
        l = QHBoxLayout(r)
        l.setContentsMargins(12, 8, 12, 8)
        p = w.styled(path, 12, 500, mono=True, elide=True)
        l.addWidget(p, 1)
        if remove:
            b = QPushButton("Remove")
            b.setCursor(Qt.PointingHandCursor)
            b.setAccessibleName(f"Remove {path} from the list")
            b.setStyleSheet(f"border: 0; background: transparent; color: {C['red_t']}; min-height: 20px; padding: 0;"
                            "font-size: 12px; font-weight: 600;")
            b.clicked.connect(remove)
            l.addWidget(b)
        else:
            l.addWidget(w.styled(note, 12, 500, C["muted"]))
        return r

    def add_share(self):
        text = self.share_in.text().strip().replace("/", "\\").rstrip("\\")
        if not ds.valid_share(text):
            self.share_msg.setText("Type a share address like \\\\NAS\\Media (two back-slashes, the computer "
                                   "name, a back-slash, the share name).")
            return
        s = self.state.settings
        if text.lower() not in {x.lower() for x in s.get("shares", [])}:
            s.set("shares", s.get("shares", []) + [text])
        self.share_in.clear()
        self.share_msg.setText(f"Checking {text}…")

        def check():
            ok = os.path.isdir(text)
            self.state.bridge.share_checked.emit(text, ok)
        threading.Thread(target=check, daemon=True).start()

    def on_share_checked(self, text, ok):
        self.share_msg.setText(f"{text} is reachable." if ok else
                               f"{text} can't be reached right now. It's saved and will show as offline until it's "
                               "available. If it needs a password, open it once in File Explorer first.")
        self.state.drives = self.state.list_drives()
        self.refresh()
        self.state.bridge.changed.emit()

    def remove_share(self, root):
        s = self.state.settings
        r = os.path.normcase(root.rstrip("\\"))
        s.set("shares", [x for x in s.get("shares", []) if os.path.normcase(x.rstrip("\\")) != r])
        self.state.drives = self.state.list_drives()
        self.refresh()
        self.state.bridge.changed.emit()

    def toggle_drive(self, root, on):
        s = self.state.settings
        chosen = s.get("drives")
        chosen = set(chosen if chosen is not None else [d["root"] for d in self.state.drives if not d.get("network")])
        (chosen.add if on else chosen.discard)(root)
        s.set("drives", sorted(chosen))

    def toggle_usb(self, on):
        self.state.settings.set("include_usb", on)
        self.state.drives = self.state.list_drives()
        self.refresh()

    def add_folder(self):
        p = QFileDialog.getExistingDirectory(self, "A folder DriveSift should never scan or touch")
        if p:
            s = self.state.settings
            s.set("excluded", sorted(set(s.get("excluded", [])) | {os.path.normpath(p)}))
            self.refresh()

    def remove_folder(self, p):
        s = self.state.settings
        s.set("excluded", [x for x in s.get("excluded", []) if x != p])
        self.refresh()

    def open_log(self):
        path = os.path.join(ds.data_dir(), "removed.log")
        if not os.path.exists(path):
            tell(self, "Log", "Nothing has been removed yet.")
        elif os.name == "nt":
            os.startfile(path)  # noqa: S606 - opens a text file DriveSift wrote


# ----------------------------------------------------------------------------
# Window
# ----------------------------------------------------------------------------

class MainWindow(QMainWindow):
    def __init__(self, state=None):
        super().__init__()
        self.state = state or State()
        self.setWindowTitle("DriveSift")
        self.resize(1440, 900)
        self.setMinimumSize(1100, 720)
        root = QWidget()
        root.setObjectName("root")
        lay = QHBoxLayout(root)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)
        self.sidebar = Sidebar(self.go)
        lay.addWidget(self.sidebar)
        self.stack = QStackedWidget()
        lay.addWidget(self.stack, 1)
        self.setCentralWidget(root)
        self.pages = {
            "overview": OverviewPage(self.state, self.go),
            "scan": ScanPage(self.state, self.go),
            "large": LargeFilesPage(self.state, self.go),
            "review": ReviewPage(self.state, self.go),
            "shrink": ShrinkPage(self.state, self.go),
            "temp": TempPage(self.state, self.go),
            "settings": SettingsPage(self.state, self.go),
        }
        for p in self.pages.values():
            self.stack.addWidget(p)
        self.current = None
        self.state.bridge.changed.connect(self.on_changed)

    def go(self, key, start=False, roots=None, back=None):
        self.current = key
        self.sidebar.select(key)
        page = self.pages[key]
        self.stack.setCurrentWidget(page)
        if hasattr(page, "refresh"):
            page.refresh()
        if key == "scan" and (start or roots):
            page.back = back
            page.start(roots)
        self.update_badges()

    def on_changed(self):
        self.update_badges()
        if self.current in ("overview", "large", "review") and not self.state.scanning:
            self.pages[self.current].refresh()

    def update_badges(self):
        st = self.state
        n = len(st.over_threshold())
        self.sidebar.set_badge("large", str(n) if n else "")
        t = st.temp_total(only_checked=True)
        self.sidebar.set_badge("temp", f"{t / ds.GB:.0f} GB" if t >= ds.GB else "")

    def closeEvent(self, e):
        st = self.state
        if st.job and st.job.running():
            if not ask(self, "DriveSift", "A video is still being shrunk. Stop it and close?", "Stop and close",
                       "Keep going"):
                e.ignore()
                return
            st.job.cancel()
        self.pages["scan"].stop()
        st.settings.save()
        e.accept()


def dark_title_bar(window):
    """Windows 10/11: make the title bar match the dark app."""
    if os.name != "nt":
        return
    try:
        hwnd = int(window.winId())
        on = ctypes.c_int(1)
        for attr in (20, 19):
            if ctypes.windll.dwmapi.DwmSetWindowAttribute(hwnd, attr, ctypes.byref(on), 4) == 0:
                break
        color = ctypes.c_int(0x00200D0B)  # #0B0D20 as 0x00BBGGRR (Windows 11)
        ctypes.windll.dwmapi.DwmSetWindowAttribute(hwnd, 35, ctypes.byref(color), 4)
    except Exception:  # noqa: BLE001
        pass


def create_app(argv=None):
    if os.name == "nt":
        try:
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("unknownleaves.DriveSift")
        except (OSError, AttributeError):
            pass
    app = QApplication.instance() or QApplication(argv or sys.argv)
    app.setApplicationName(ds.APP_NAME)
    app.setStyle("Fusion")
    w.load_fonts()
    w.NO_MOTION = w.reduced_motion()
    check = w.write_check_svg(ds.data_dir())
    app.setStyleSheet(w.stylesheet().replace("CHECK_SVG", check))
    app.setFont(w.font(14, 500))
    ico = ds.resource_path("assets", "drivesift.ico")
    app.setWindowIcon(QIcon(ico) if ico else QIcon(w.app_icon_pixmap(64)))
    return app


def crash_log():
    """If DriveSift ever crashes, the reason is written to %LOCALAPPDATA%\\DriveSift\\crash.log (on this PC only)."""
    import faulthandler
    import traceback
    try:
        f = open(os.path.join(ds.data_dir(), "crash.log"), "w", encoding="utf-8")  # noqa: SIM115 - open for the app's life
    except OSError:
        return
    faulthandler.enable(f)

    def hook(kind, value, tb):
        f.write("".join(traceback.format_exception(kind, value, tb)))
        f.flush()
        sys.__excepthook__(kind, value, tb)
    sys.excepthook = hook


def main():
    selftest = "--selftest" in sys.argv
    crash_log()
    app = create_app()
    state = State()
    state.load()
    win = MainWindow(state)
    win.show()
    dark_title_bar(win)
    win.go("overview")
    if selftest:  # used by the build check: open every screen, then quit
        keys = list(win.pages)
        for i, key in enumerate(keys):
            QTimer.singleShot(300 * (i + 1), lambda k=key: win.go(k) if k != "scan" else None)
        QTimer.singleShot(300 * len(keys) + 1500, lambda: app.exit(0 if win.isVisible() else 3))
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
