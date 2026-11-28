"""DriveSift look: colours, fonts, stylesheet, icons and the painted charts.

Every animation shares one timer that only runs while something is actually moving and the
window is visible, so the app uses no CPU when it sits idle.
"""
import math
import os
import time

from PySide6.QtCore import QByteArray, QPointF, QRectF, QSize, Qt, QTimer, Signal
from PySide6.QtGui import (QColor, QConicalGradient, QFont, QFontDatabase, QIcon, QPainter, QPainterPath,
                           QPen, QPixmap)
from PySide6.QtSvg import QSvgRenderer
from PySide6.QtWidgets import (QCheckBox, QFrame, QHBoxLayout, QLabel, QPushButton, QSizePolicy, QVBoxLayout,
                               QWidget)

import drivesift_core as ds

C = {
    "bg": "#0B0D20", "panel": "#12152F", "card": "#0F1230", "line": "#22264A", "line2": "#2C3160",
    "track": "#1F2347", "text": "#E8EAF6", "muted": "#A3A8C8", "soft": "#C9CDE6", "faint": "#5B6190",
    "accent": "#5E43E6", "accent_hi": "#6E55F0", "sel_bg": "#1B1C4A", "violet": "#8C7BFF", "lav": "#C3BCFF",
    "cyan": "#22D3EE", "cyan_t": "#67E8F9", "pink": "#F0459B", "pink_t": "#FF8CC6", "amber": "#FBBF24",
    "green": "#34D399", "green_t": "#7EE2B8", "red": "#FB7185", "red_t": "#FF9AA8", "hover": "#171B3D",
}
UI = "Manrope"
MONO = "JetBrains Mono"


def load_fonts():
    global UI, MONO
    folder = ds.resource_path("assets", "fonts")
    if folder:
        for name in sorted(os.listdir(folder)):
            if name.endswith(".ttf"):
                QFontDatabase.addApplicationFont(os.path.join(folder, name))
    fams = set(QFontDatabase.families())
    if "Manrope" not in fams:
        UI = "Segoe UI"
    if "JetBrains Mono" not in fams:
        MONO = "Consolas"


def font(px, weight=500, mono=False):
    f = QFont(MONO if mono else UI)
    f.setPixelSize(px)
    f.setWeight(QFont.Weight(weight))
    return f


def stylesheet():
    return f"""
* {{ color: {C['text']}; }}
QMainWindow, QWidget#root, QWidget#page, QScrollArea, QScrollArea > QWidget > QWidget {{ background: {C['bg']}; }}
QScrollArea {{ border: 0; }}
QFrame#card {{ background: {C['panel']}; border: 1px solid {C['line']}; border-radius: 18px; }}
QFrame#inner {{ background: {C['card']}; border: 1px solid {C['line']}; border-radius: 14px; }}
QFrame#violetBox {{ background: #17193F; border: 1px solid {C['line2']}; border-radius: 14px; }}
QWidget#sidebar {{ background: {C['panel']}; border-right: 1px solid {C['line']}; }}
QLabel {{ background: transparent; }}
QLabel#h1 {{ font-size: 28px; font-weight: 800; }}
QLabel#h2 {{ font-size: 16px; font-weight: 800; }}
QLabel#sub {{ color: {C['muted']}; font-size: 14px; }}
QLabel#eyebrow {{ color: {C['muted']}; font-size: 11px; font-weight: 800; letter-spacing: 1px; }}
QLabel#muted {{ color: {C['muted']}; font-size: 12px; }}
QLabel#soft {{ color: {C['soft']}; font-size: 12px; }}
QLabel#mono {{ font-family: "{MONO}"; font-size: 12px; color: {C['muted']}; }}
QPushButton {{ border-radius: 12px; padding: 0 18px; min-height: 44px; font-weight: 700; }}
QPushButton#primary {{ background: {C['accent']}; color: white; border: 0; }}
QPushButton#primary:hover {{ background: {C['accent_hi']}; }}
QPushButton#primary:disabled {{ background: #2A2D5A; color: {C['muted']}; }}
QPushButton#ghost {{ background: {C['panel']}; border: 1px solid {C['line2']}; }}
QPushButton#ghost:hover {{ background: {C['hover']}; }}
QPushButton#ghost:disabled {{ color: {C['faint']}; }}
QPushButton#outline {{ background: transparent; border: 1px solid {C['line2']}; color: {C['lav']}; }}
QPushButton#outline:hover {{ background: {C['hover']}; }}
QPushButton#outline:disabled {{ color: {C['faint']}; }}
QPushButton#danger {{ background: #2A1220; border: 1px solid #4A1C24; color: {C['red_t']}; }}
QPushButton#danger:hover {{ background: #3A1828; }}
QPushButton#small {{ min-height: 36px; border-radius: 9px; padding: 0 12px; font-size: 12px; font-weight: 600;
    background: transparent; border: 1px solid {C['line2']}; }}
QPushButton#small:hover {{ background: {C['hover']}; }}
QPushButton#link {{ background: transparent; border: 0; color: #A99BFF; padding: 0; min-height: 20px;
    font-size: 13px; font-weight: 700; text-align: left; }}
QPushButton#link:hover {{ color: {C['lav']}; }}
QPushButton#seg {{ min-height: 36px; min-width: 72px; border-radius: 9px; padding: 0 12px; border: 0;
    background: transparent; color: {C['soft']}; font-size: 13px; }}
QPushButton#seg:checked {{ background: {C['accent']}; color: white; }}
QPushButton#nav {{ text-align: left; min-height: 44px; border-radius: 10px; padding: 0 12px; border: 0;
    background: transparent; color: {C['soft']}; font-size: 14px; font-weight: 600; }}
QPushButton#nav:hover {{ background: {C['hover']}; }}
QPushButton#nav:checked {{ background: {C['sel_bg']}; color: white; border: 1px solid {C['line2']}; }}
QPushButton#budget {{ text-align: left; min-height: 58px; border-radius: 12px; padding: 8px 12px;
    background: {C['card']}; border: 1px solid {C['line']}; font-weight: 700; font-size: 13px; }}
QPushButton#budget:checked {{ background: {C['sel_bg']}; border: 1px solid {C['violet']}; }}
QCheckBox, QRadioButton {{ spacing: 10px; font-size: 13px; background: transparent; }}
QCheckBox::indicator, QRadioButton::indicator {{ width: 18px; height: 18px; }}
QCheckBox::indicator {{ border-radius: 5px; border: 1px solid {C['line2']}; background: {C['bg']}; }}
QCheckBox::indicator:checked {{ background: {C['accent_hi']}; border: 1px solid {C['accent_hi']};
    image: url(CHECK_SVG); }}
QCheckBox::indicator:disabled {{ background: {C['track']}; }}
QRadioButton::indicator {{ border-radius: 9px; border: 1px solid {C['line2']}; background: {C['bg']}; }}
QRadioButton::indicator:checked {{ border: 1px solid {C['accent_hi']}; background: qradialgradient(cx:0.5,
    cy:0.5, radius:0.5, fx:0.5, fy:0.5, stop:0 white, stop:0.38 white, stop:0.45 {C['accent_hi']}, stop:1 {C['accent_hi']}); }}
QComboBox {{ min-height: 40px; border-radius: 10px; border: 1px solid {C['line2']}; background: {C['bg']};
    padding: 0 10px; font-size: 13px; font-weight: 600; }}
QComboBox::drop-down {{ border: 0; width: 28px; }}
QComboBox QAbstractItemView {{ background: {C['panel']}; border: 1px solid {C['line2']};
    selection-background-color: {C['sel_bg']}; outline: 0; }}
QSlider::groove:horizontal {{ height: 6px; border-radius: 3px; background: {C['track']}; }}
QSlider::sub-page:horizontal {{ height: 6px; border-radius: 3px; background: {C['violet']}; }}
QSlider::handle:horizontal {{ width: 18px; height: 18px; margin: -7px 0; border-radius: 9px; background: white; }}
QScrollBar:vertical {{ background: transparent; width: 10px; margin: 4px 2px; }}
QScrollBar::handle:vertical {{ background: {C['line2']}; border-radius: 3px; min-height: 40px; }}
QScrollBar::add-line, QScrollBar::sub-line, QScrollBar::add-page, QScrollBar::sub-page {{ height: 0; background: none; }}
QToolTip {{ background: {C['panel']}; color: {C['text']}; border: 1px solid {C['line2']}; padding: 6px; }}
QMessageBox {{ background: {C['panel']}; }}
QMessageBox QPushButton {{ min-width: 90px; background: {C['card']}; border: 1px solid {C['line2']}; }}
"""


# ----------------------------------------------------------------------------
# Icons (stroke icons from the designs)
# ----------------------------------------------------------------------------

ICONS = {
    "overview": '<rect x="3" y="3" width="7" height="7" rx="2"/><rect x="14" y="3" width="7" height="7" rx="2"/>'
                '<rect x="3" y="14" width="7" height="7" rx="2"/><rect x="14" y="14" width="7" height="7" rx="2"/>',
    "scan": '<circle cx="12" cy="12" r="9"/><circle cx="12" cy="12" r="4"/><path d="M12 12 L19 5"/>',
    "large": '<path d="M14 3H6a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V9z"/><path d="M14 3v6h6"/>'
             '<path d="M8 17h8M8 13h5"/>',
    "shrink": '<path d="M4 4l6 6M10 5v5H5M20 4l-6 6M14 5v5h5M4 20l6-6M10 19v-5H5M20 20l-6-6M14 19v-5h5"/>',
    "temp": '<path d="M3 6h18M8 6V4h8v2M6 6l1 14h10l1-14"/><path d="M10 11v5M14 11v5"/>',
    "settings": '<circle cx="12" cy="12" r="3"/><path d="M12 2v3M12 19v3M2 12h3M19 12h3M4.9 4.9l2.1 2.1M17 17l2.1 '
                '2.1M4.9 19.1L7 17M17 7l2.1-2.1"/>',
    "file": '<path d="M14 3H6a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V9z"/><path d="M14 3v6h6"/>',
    "check": '<path d="M5 12.5l4.5 4.5L19 7.5"/>',
    "review": '<path d="M3 7a2 2 0 0 1 2-2h4l2 2h8a2 2 0 0 1 2 2v8a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z"/>'
              '<path d="M9 13l2 2 4-4"/>',
    "folder": '<path d="M3 7a2 2 0 0 1 2-2h4l2 2h8a2 2 0 0 1 2 2v8a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z"/>',
    "network": '<rect x="3" y="3" width="18" height="7" rx="2"/><path d="M7 6.5h.01M12 10v5M5 19h14M12 15v4"/>'
               '<circle cx="12" cy="19" r="1.5"/>',
    "up": '<path d="M12 19V5M5 12l7-7 7 7"/>',
}


def svg_icon(name, color, size=18, stroke=2.0):
    svg = (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" width="{size}" height="{size}" '
           f'fill="none" stroke="{color}" stroke-width="{stroke}" stroke-linecap="round" stroke-linejoin="round">'
           f'{ICONS[name]}</svg>')
    r = QSvgRenderer(QByteArray(svg.encode()))
    pm = QPixmap(size * 2, size * 2)
    pm.fill(Qt.transparent)
    p = QPainter(pm)
    r.render(p)
    p.end()
    pm.setDevicePixelRatio(2)
    return pm


def nav_icon(name):
    ic = QIcon()
    ic.addPixmap(svg_icon(name, C["soft"]), QIcon.Normal, QIcon.Off)
    ic.addPixmap(svg_icon(name, "#FFFFFF"), QIcon.Normal, QIcon.On)
    return ic


def write_check_svg(folder):
    path = os.path.join(folder, "check.svg")
    if not os.path.exists(path):
        with open(path, "w", encoding="utf-8") as f:
            f.write('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" stroke="white" '
                    'stroke-width="3" stroke-linecap="round" stroke-linejoin="round"><path d="M5 12.5l4.5 4.5L19 7.5"/></svg>')
    return path.replace("\\", "/")


def app_icon_pixmap(size=34):
    path = ds.resource_path("assets", "drivesift.svg")
    pm = QPixmap(size * 2, size * 2)
    pm.fill(Qt.transparent)
    if path:
        p = QPainter(pm)
        QSvgRenderer(path).render(p)
        p.end()
    pm.setDevicePixelRatio(2)
    return pm


# ----------------------------------------------------------------------------
# Animation clock: one ~60 fps timer, running only while something moves
# ----------------------------------------------------------------------------

class Clock:
    timer = None
    subs = set()

    @classmethod
    def add(cls, w):
        cls.subs.add(w)
        if cls.timer is None:
            cls.timer = QTimer()
            cls.timer.setTimerType(Qt.PreciseTimer)
            cls.timer.timeout.connect(cls._tick)
        if not cls.timer.isActive():
            cls.timer.start(16)

    @classmethod
    def remove(cls, w):
        cls.subs.discard(w)
        if not cls.subs and cls.timer:
            cls.timer.stop()

    @classmethod
    def _tick(cls):
        for w in list(cls.subs):
            try:
                visible = w.isVisible() and not (w.window().windowState() & Qt.WindowMinimized)
            except RuntimeError:  # widget deleted
                cls.subs.discard(w)
                continue
            if visible:
                w.update()
            if not w.animating():
                cls.subs.discard(w)
        if not cls.subs:
            cls.timer.stop()


def ease(t):
    t = min(max(t, 0.0), 1.0)
    return 1 - (1 - t) ** 3


class Animated(QWidget):
    """A widget with an entry animation (0 -> 1 over `duration`) and optional looping."""

    duration = 1.1
    looping = False

    def __init__(self, parent=None):
        super().__init__(parent)
        self.t0 = time.monotonic()
        self.delay = 0.0

    def replay(self, delay=0.0):
        self.t0 = time.monotonic()
        self.delay = delay
        Clock.add(self)
        self.update()

    def progress(self):
        return ease((time.monotonic() - self.t0 - self.delay) / self.duration)

    def animating(self):
        return self.looping or time.monotonic() - self.t0 - self.delay < self.duration

    def set_looping(self, on):
        self.looping = on
        if on:
            Clock.add(self)

    def showEvent(self, e):
        super().showEvent(e)
        if self.animating():
            Clock.add(self)


def reduced_motion():
    """Windows 'Animation effects' off -> no animations."""
    if os.name != "nt":
        return False
    try:
        import ctypes
        on = ctypes.c_int(1)
        ctypes.windll.user32.SystemParametersInfoW(0x1042, 0, ctypes.byref(on), 0)  # SPI_GETCLIENTAREAANIMATION
        return not on.value
    except (OSError, AttributeError):
        return False


NO_MOTION = False


# ----------------------------------------------------------------------------
# Charts
# ----------------------------------------------------------------------------

class Ring(Animated):
    """Drive-usage ring with the percentage in the middle (Overview)."""
    duration = 1.4

    def __init__(self, fraction=0.0, color="#22D3EE", size=120, parent=None):
        super().__init__(parent)
        self.fraction, self.color, self.side = fraction, QColor(color), size
        self.setFixedSize(size, size)

    def set_value(self, fraction, color):
        self.fraction, self.color = fraction, QColor(color)
        self.replay()

    def paintEvent(self, e):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        s = self.side
        w = s * 0.1
        r = QRectF(w / 2 + 6, w / 2 + 6, s - w - 12, s - w - 12)
        p.setPen(QPen(QColor(C["track"]), w, Qt.SolidLine, Qt.FlatCap))
        p.drawEllipse(r)
        f = self.fraction * (1 if NO_MOTION else self.progress())
        if f > 0:
            p.setPen(QPen(self.color, w, Qt.SolidLine, Qt.RoundCap))
            p.drawArc(r, 90 * 16, int(-f * 360 * 16))
        p.setPen(QColor(C["text"]))
        p.setFont(font(int(s * 0.2), 800, mono=True))
        p.drawText(QRectF(0, s * 0.30, s, s * 0.28), Qt.AlignCenter, f"{round(self.fraction * 100)}%")
        p.setPen(QColor(C["muted"]))
        p.setFont(font(11, 500))
        p.drawText(QRectF(0, s * 0.56, s, 16), Qt.AlignCenter, "used")


class Bar(Animated):
    """A rounded bar that grows from the left. segments = [(value, colour)], drawn with small gaps."""

    def __init__(self, segments=None, height=6, radius=None, gap=3, track=True, parent=None):
        super().__init__(parent)
        self.segments = segments or []
        self.h, self.gap, self.track = height, gap, track
        self.radius = height / 2 if radius is None else radius
        self.total = None
        self.striped = False
        self.setFixedHeight(height)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)

    def set_segments(self, segments, total=None, animate=True):
        self.segments, self.total = segments, total
        if animate:
            self.replay()
        else:
            self.update()

    def set_striped(self, on):
        self.striped = on
        self.set_looping(on)

    def paintEvent(self, e):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        W, H, rad = self.width(), self.h, self.radius
        clip = QPainterPath()
        clip.addRoundedRect(QRectF(0, 0, W, H), rad, rad)
        p.setClipPath(clip)
        if self.track:
            p.fillRect(QRectF(0, 0, W, H), QColor(C["track"]))
        total = self.total or sum(v for v, _ in self.segments) or 1
        grow = 1 if NO_MOTION else self.progress()
        x = 0.0
        n = len(self.segments)
        for i, (v, col) in enumerate(self.segments):
            w = W * v / total * grow
            if w <= 0:
                continue
            seg = QPainterPath()
            seg.addRoundedRect(QRectF(x, 0, w, H), rad if n == 1 else 0, rad if n == 1 else 0)
            p.fillPath(seg, QColor(col))
            if self.striped:
                off = (time.monotonic() * 22) % 22
                p.save()
                p.setClipPath(seg, Qt.IntersectClip)
                pen = QPen(QColor(255, 255, 255, 40), 6)
                p.setPen(pen)
                xx = -22 + off
                while xx < x + w + H:
                    p.drawLine(QPointF(xx, H), QPointF(xx + H, 0))
                    xx += 11
                p.restore()
            x += w + (self.gap if i < n - 1 else 0)


class Treemap(Animated):
    """Squarified treemap of where the space goes. Items: (label, bytes, colour[, key]).
    Clicking a block that has a key emits picked(key)."""
    duration = 0.8
    picked = Signal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.items = []
        self.rects = []
        self.hover = -1
        self.setMinimumHeight(176)
        self.setMouseTracking(True)

    def set_items(self, items):
        self.items = [i for i in items if i[1] > 0]
        self.rects = self._layout(self.width(), self.height())
        self.hover = -1
        self.replay()

    def mousePressEvent(self, e):
        for item, r in self.rects:
            if r.contains(e.position()) and len(item) > 3 and item[3]:
                self.picked.emit(item[3])
                return

    def _layout(self, W, H):
        items = sorted(self.items, key=lambda i: -i[1])[:12]
        total = sum(i[1] for i in items) or 1
        rects = []

        def worst(row, w):
            s = sum(v for v in row)
            return max(max(w * w * v / (s * s), (s * s) / (w * w * v)) for v in row) if s and w else 1e9

        rect = [0.0, 0.0, float(W), float(H)]
        vals = [i[1] / total * W * H for i in items]
        idx = 0
        while idx < len(vals):
            x, y, w, h = rect
            side = min(w, h)
            row = [vals[idx]]
            j = idx + 1
            while j < len(vals) and worst(row + [vals[j]], side) <= worst(row, side):
                row.append(vals[j])
                j += 1
            s = sum(row)
            if w >= h:  # stack the row vertically on the left
                cw = s / h if h else 0
                yy = y
                for k, v in enumerate(row):
                    rh = v / cw if cw else 0
                    rects.append((items[idx + k], QRectF(x, yy, cw, rh)))
                    yy += rh
                rect = [x + cw, y, w - cw, h]
            else:
                rh = s / w if w else 0
                xx = x
                for k, v in enumerate(row):
                    cw = v / rh if rh else 0
                    rects.append((items[idx + k], QRectF(xx, y, cw, rh)))
                    xx += cw
                rect = [x, y + rh, w, h - rh]
            idx = j
        return rects

    def resizeEvent(self, e):
        self.rects = self._layout(self.width(), self.height())

    def mouseMoveEvent(self, e):
        h = next((i for i, (_, r) in enumerate(self.rects) if r.contains(e.position())), -1)
        if h != self.hover:
            self.hover = h
            if h >= 0:
                label, v = self.rects[h][0][:2]
                self.setToolTip(f"{label}: {ds.fmt_size(v)}")
            item = self.rects[h][0] if h >= 0 else ()
            self.setCursor(Qt.PointingHandCursor if len(item) > 3 and item[3] else Qt.ArrowCursor)
            self.update()

    def leaveEvent(self, e):
        self.hover = -1
        self.update()

    def paintEvent(self, e):
        if not self.rects:
            self.rects = self._layout(self.width(), self.height())
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        a = 1 if NO_MOTION else self.progress()
        for i, (item, r) in enumerate(self.rects):
            label, v, col = item[:3]
            rr = r.adjusted(2, 2, -2, -2)
            if rr.width() < 2 or rr.height() < 2:
                continue
            c = QColor(col)
            if i == self.hover:
                c = c.lighter(118)
            c.setAlphaF(a)
            path = QPainterPath()
            path.addRoundedRect(rr, 10, 10)
            p.fillPath(path, c)
            if rr.width() > 54 and rr.height() > 40:
                p.setPen(QColor(232, 234, 246, int(255 * a)))
                p.setFont(font(12, 700))
                p.drawText(rr.adjusted(10, 8, -8, -8), Qt.AlignLeft | Qt.AlignTop, label)
                p.setFont(font(18 if rr.width() > 150 and rr.height() > 80 else 13, 700, mono=True))
                p.drawText(rr.adjusted(10, 8, -8, -8), Qt.AlignLeft | Qt.AlignBottom, ds.fmt_size(v))


class Radar(Animated):
    """The scan screen's radar: a sweep that turns while a scan runs; found files blip in."""
    duration = 0.6

    def __init__(self, size=300, parent=None):
        super().__init__(parent)
        self.side = size
        self.setFixedSize(size, size)
        self.percent = 0
        self.eta = ""
        self.blips = []  # (angle, radius 0..1, colour, born)

    def set_active(self, on):
        self.set_looping(on)
        self.update()

    def add_blip(self, color):
        a = (time.monotonic() * 360 / 2.6) % 360
        self.blips = [b for b in self.blips if time.monotonic() - b[3] < 2.6][-8:]
        self.blips.append((a, 0.35 + 0.55 * ((len(self.blips) * 0.37) % 1), QColor(color), time.monotonic()))

    def paintEvent(self, e):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        s = self.side
        c = QPointF(s / 2, s / 2)
        circle = QPainterPath()
        circle.addEllipse(QRectF(0, 0, s, s))
        p.fillPath(circle, QColor(C["card"]))
        p.setClipPath(circle)
        p.setPen(QPen(QColor(C["line"]), 1))
        for r in (s / 2 - 1, s / 2 - 50, s / 2 - 100):
            p.drawEllipse(c, r, r)
        p.setPen(QPen(QColor("#1C2046"), 1))
        p.drawLine(QPointF(s / 2, 0), QPointF(s / 2, s))
        p.drawLine(QPointF(0, s / 2), QPointF(s, s / 2))
        now = time.monotonic()
        if self.looping and not NO_MOTION:
            angle = (now * 360 / 2.6) % 360
            g = QConicalGradient(c, -angle + 90)
            g.setColorAt(0.0, QColor(34, 211, 238, 110))
            g.setColorAt(0.2, QColor(34, 211, 238, 0))
            g.setColorAt(1.0, QColor(34, 211, 238, 0))
            p.setBrush(g)
            p.setPen(Qt.NoPen)
            p.drawEllipse(c, s / 2, s / 2)
        for a, rad, col, born in self.blips:
            age = (now - born) / 2.6
            if age >= 1:
                continue
            k = 0.4 + 1.2 * age
            col = QColor(col)
            col.setAlphaF(max(0.0, 1 - age))
            p.setBrush(col)
            p.setPen(Qt.NoPen)
            x = s / 2 + math.cos(math.radians(a - 90)) * rad * s / 2
            y = s / 2 + math.sin(math.radians(a - 90)) * rad * s / 2
            p.drawEllipse(QPointF(x, y), 7 * k, 7 * k)
        p.setClipping(False)
        p.setPen(QPen(QColor(C["line"]), 1))
        p.setBrush(Qt.NoBrush)
        p.drawEllipse(QRectF(0.5, 0.5, s - 1, s - 1))
        p.setPen(QColor(C["text"]))
        p.setFont(font(52, 800, mono=True))
        p.drawText(QRectF(0, s / 2 - 46, s, 64), Qt.AlignCenter, f"{self.percent}%")
        p.setPen(QColor(C["muted"]))
        p.setFont(font(13, 500))
        p.drawText(QRectF(0, s / 2 + 18, s, 20), Qt.AlignCenter, self.eta)


class Sparkline(QWidget):
    def __init__(self, color="#22D3EE", parent=None):
        super().__init__(parent)
        self.values = []
        self.color = QColor(color)
        self.setFixedHeight(70)

    def push(self, v):
        self.values = (self.values + [v])[-24:]
        self.update()

    def paintEvent(self, e):
        if len(self.values) < 2:
            return
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        W, H = self.width(), self.height()
        top = max(self.values) * 1.15 or 1
        path = QPainterPath()
        n = len(self.values)
        for i, v in enumerate(self.values):
            pt = QPointF(W * i / (n - 1), H - 6 - (H - 12) * v / top)
            path.moveTo(pt) if i == 0 else path.lineTo(pt)
        p.setPen(QPen(self.color, 2.5, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
        p.drawPath(path)


class LoadBars(QWidget):
    """Live CPU history while shrinking: one bar per second."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.values = [0.0] * 28
        self.setFixedHeight(90)

    def push(self, v):
        self.values = (self.values + [max(0.0, min(v, 1.0))])[-28:]
        self.update()

    def paintEvent(self, e):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        n = len(self.values)
        gap = 4
        bw = (self.width() - gap * (n - 1)) / n
        H = self.height()
        for i, v in enumerate(self.values):
            h = max(3, H * v)
            path = QPainterPath()
            path.addRoundedRect(QRectF(i * (bw + gap), H - h, bw, h + 3), 3, 3)
            p.fillPath(path, QColor(C["pink"] if i % 4 == 3 else C["violet"]))


class ColumnChart(Animated):
    """'Freed so far' monthly columns (Temp cleaner)."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.cols = []
        self.setFixedHeight(130)

    def set_cols(self, cols):
        self.cols = cols
        self.replay()

    def paintEvent(self, e):
        if not self.cols:
            return
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        n = len(self.cols)
        gap = 10
        bw = (self.width() - gap * (n - 1)) / n
        top = max(v for _, v in self.cols) or 1
        H = self.height() - 20
        g = 1 if NO_MOTION else self.progress()
        for i, (label, v) in enumerate(self.cols):
            last = i == n - 1
            h = max(2, H * 0.92 * v / top * g)
            path = QPainterPath()
            path.addRoundedRect(QRectF(i * (bw + gap), H - h, bw, h + 6), 6, 6)
            p.save()
            p.setClipRect(QRectF(0, 0, self.width(), H))
            p.fillPath(path, QColor(C["green_t"] if last else C["green"]))
            p.restore()
            p.setPen(QColor(C["text"] if last else C["muted"]))
            p.setFont(font(11, 700 if last else 500))
            p.drawText(QRectF(i * (bw + gap), H + 4, bw, 16), Qt.AlignCenter, label)


class Dot(QWidget):
    """A small status dot that gently pulses (8 frames a second, only when visible)."""

    def __init__(self, color="#34D399", size=8, pulse=True, parent=None):
        super().__init__(parent)
        self.color = QColor(color)
        self.setFixedSize(size, size)
        self.alpha = 1.0
        self.timer = QTimer(self)
        self.timer.timeout.connect(self._step)
        self.pulse = pulse and not NO_MOTION

    def showEvent(self, e):
        if self.pulse:
            self.timer.start(125)

    def hideEvent(self, e):
        self.timer.stop()

    def _step(self):
        if self.window().windowState() & Qt.WindowMinimized:
            return
        self.alpha = 0.675 + 0.325 * math.cos(time.monotonic() * math.pi)
        self.update()

    def paintEvent(self, e):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        c = QColor(self.color)
        c.setAlphaF(self.alpha)
        p.setBrush(c)
        p.setPen(Qt.NoPen)
        p.drawEllipse(self.rect())


class Swatch(QWidget):
    def __init__(self, color, w=10, h=10, radius=3, parent=None):
        super().__init__(parent)
        self.color, self.radius = QColor(color), radius
        self.setFixedSize(w, h)

    def set_color(self, color):
        self.color = QColor(color)
        self.update()

    def paintEvent(self, e):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        path = QPainterPath()
        path.addRoundedRect(QRectF(self.rect()), self.radius, self.radius)
        p.fillPath(path, self.color)


class FileTile(QWidget):
    """Coloured square with a file icon (Large files detail panel)."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.color = QColor(C["cyan"])
        self.setFixedSize(44, 44)
        self.icon = svg_icon("file", "#0B0D20", 22, 2.2)

    def set_color(self, c):
        self.color = QColor(c)
        self.update()

    def paintEvent(self, e):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        path = QPainterPath()
        path.addRoundedRect(QRectF(self.rect()), 12, 12)
        p.fillPath(path, self.color)
        p.drawPixmap(11, 11, self.icon)


# ----------------------------------------------------------------------------
# Small layout helpers
# ----------------------------------------------------------------------------

def label(text="", name=None, wrap=False, rich=False, parent=None):
    lb = QLabel(text, parent)
    if name:
        lb.setObjectName(name)
    if wrap:
        lb.setWordWrap(True)
    lb.setTextFormat(Qt.RichText if rich else Qt.PlainText)
    return lb


class ElidedLabel(QLabel):
    """One line of text that ends in '…' when there isn't room (file names, folder paths)."""

    def __init__(self, text="", color=None):
        super().__init__(text)
        self._color = QColor(color or C["text"])
        self.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        self.setMinimumWidth(30)

    def setText(self, text):
        super().setText(text)
        self.setToolTip(text if len(text) > 30 else "")
        self.update()

    def sizeHint(self):
        fm = self.fontMetrics()
        return QSize(fm.horizontalAdvance(self.text()), fm.height())

    def minimumSizeHint(self):
        return QSize(30, self.fontMetrics().height())

    def paintEvent(self, e):
        p = QPainter(self)
        p.setFont(self.font())
        p.setPen(self._color)
        text = self.fontMetrics().elidedText(self.text(), Qt.ElideMiddle if os.sep in self.text() else Qt.ElideRight,
                                             self.width())
        p.drawText(self.rect(), int(self.alignment() | Qt.AlignVCenter), text)


def styled(text, px=14, weight=500, color=None, mono=False, wrap=False, elide=False):
    if elide:
        lb = ElidedLabel(text, color)
        lb.setFont(font(px, weight, mono))
        lb.setFixedHeight(lb.fontMetrics().height() + 2)
        return lb
    lb = QLabel(text)
    lb.setFont(font(px, weight, mono))
    if color:
        lb.setStyleSheet(f"color: {color};")
    lb.setWordWrap(wrap)
    return lb


def card(name="card", pad=(22, 20, 22, 20), spacing=14, horizontal=False):
    f = QFrame()
    f.setObjectName(name)
    lay = QHBoxLayout(f) if horizontal else QVBoxLayout(f)
    lay.setContentsMargins(*pad)
    lay.setSpacing(spacing)
    return f, lay


def hbox(*widgets, spacing=10, margins=(0, 0, 0, 0), stretch_at=None):
    w = QWidget()
    lay = QHBoxLayout(w)
    lay.setContentsMargins(*margins)
    lay.setSpacing(spacing)
    for i, x in enumerate(widgets):
        if x is None:
            lay.addStretch(1)
        elif isinstance(x, int):
            lay.addSpacing(x)
        else:
            lay.addWidget(x, 1 if i == stretch_at else 0)
    return w, lay


def vbox(*widgets, spacing=6, margins=(0, 0, 0, 0)):
    w = QWidget()
    lay = QVBoxLayout(w)
    lay.setContentsMargins(*margins)
    lay.setSpacing(spacing)
    for x in widgets:
        if x is None:
            lay.addStretch(1)
        else:
            lay.addWidget(x)
    return w, lay


def button(text, kind="primary", on_click=None):
    b = QPushButton(text)
    b.setObjectName(kind)
    b.setCursor(Qt.PointingHandCursor)
    if on_click:
        b.clicked.connect(on_click)
    return b


def chip(text, bg, fg, px=11):
    lb = QLabel(text)
    lb.setStyleSheet(f"background: {bg}; color: {fg}; border-radius: 10px; padding: 0 9px; "
                     f"font-size: {px}px; font-weight: 700;")
    lb.setFixedHeight(20)
    lb.setAlignment(Qt.AlignCenter)
    lb.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
    return lb


TAG_COLORS = {"Safe": ("#123A2C", "#7EE2B8"), "Rebuilds": ("#11384A", "#67E8F9"),
              "Close browsers": ("#3D3012", "#FCD34D"), "Permanent": ("#4A1C24", "#FF9AA8"),
              "Needs admin": ("#1C2046", "#C9CDE6")}


class ClickableRow(QFrame):
    clicked = Signal()

    def mousePressEvent(self, e):
        if e.button() == Qt.LeftButton:
            self.clicked.emit()
        super().mousePressEvent(e)


class Check(QCheckBox):
    """A checkbox with the pointing-hand cursor."""

    def __init__(self, text="", checked=False):
        super().__init__(text)
        self.setChecked(checked)
        self.setCursor(Qt.PointingHandCursor)


__all__ = [n for n in dir() if not n.startswith("_")] + ["QSize"]
