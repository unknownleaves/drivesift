"""Builds assets/drivesift.ico (16-256 px) and assets/icon.png from the SVG designs.

Small sizes use simpler drawings (thicker ring, no underline) so they stay crisp in the taskbar.
Run: python tools/make_icon.py   (needs PySide6 and Pillow)
"""
import io
import os
import sys

from PIL import Image
from PySide6.QtCore import QBuffer, QByteArray, QIODevice, Qt
from PySide6.QtGui import QGuiApplication, QImage, QPainter
from PySide6.QtSvg import QSvgRenderer

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ASSETS = os.path.join(HERE, "assets")


def ring(r, width, arcs, arrow):
    c = 2 * 3.14159 * r
    a1, a2, a3 = (x * c / 440 for x in arcs)
    s = (f'<circle cx="128" cy="128" r="{r}" fill="none" stroke="#22D3EE" stroke-width="{width}" '
         f'stroke-dasharray="{a1:.1f} {c:.1f}" transform="rotate(-90 128 128)"/>'
         f'<circle cx="128" cy="128" r="{r}" fill="none" stroke="#8C7BFF" stroke-width="{width}" '
         f'stroke-dasharray="0 {a1 + 8:.1f} {a2:.1f} {c:.1f}" transform="rotate(-90 128 128)"/>'
         f'<circle cx="128" cy="128" r="{r}" fill="none" stroke="#F0459B" stroke-width="{width}" '
         f'stroke-dasharray="0 {a1 + a2 + 16:.1f} {a3:.1f} {c:.1f}" transform="rotate(-90 128 128)"/>')
    return s + arrow


SMALL = {
    64: ring(70, 30, (150, 120, 86), '<path d="M104 112 L128 136 L152 112" fill="none" stroke="#fff" stroke-width="18" '
         'stroke-linecap="round" stroke-linejoin="round"/><path d="M104 148 L152 148" stroke="#fff" stroke-width="18" '
         'stroke-linecap="round"/>'),
    48: ring(70, 32, (150, 120, 86), '<path d="M104 112 L128 136 L152 112" fill="none" stroke="#fff" stroke-width="20" '
         'stroke-linecap="round" stroke-linejoin="round"/><path d="M104 150 L152 150" stroke="#fff" stroke-width="20" '
         'stroke-linecap="round"/>'),
    32: ring(72, 36, (150, 124, 92), '<path d="M106 116 L128 138 L150 116" fill="none" stroke="#fff" stroke-width="22" '
         'stroke-linecap="round" stroke-linejoin="round"/>'),
    16: ring(74, 44, (160, 130, 100), ""),
}


def render(svg_bytes, size):
    img = QImage(size, size, QImage.Format_ARGB32)
    img.fill(Qt.transparent)
    p = QPainter(img)
    p.setRenderHint(QPainter.Antialiasing)
    QSvgRenderer(QByteArray(svg_bytes)).render(p)
    p.end()
    buf = QBuffer()
    buf.open(QIODevice.WriteOnly)
    img.save(buf, "PNG")
    return Image.open(io.BytesIO(bytes(buf.data()))).convert("RGBA")


def main():
    QGuiApplication.instance() or QGuiApplication(sys.argv)
    with open(os.path.join(ASSETS, "drivesift.svg"), "rb") as f:
        big = f.read()
    tile = b'<rect x="6" y="6" width="244" height="244" rx="58" fill="#1A1D44"/>'
    images = {}
    for size in (256, 128, 64, 48, 40, 32, 24, 20, 16):
        key = min((k for k in SMALL if k >= size), default=None) if size <= 64 else None
        if key:
            svg = b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 256 256">' + tile + SMALL[key].encode() + b"</svg>"
        else:
            svg = big
        images[size] = render(svg, size)
    images[256].save(os.path.join(ASSETS, "drivesift.ico"),
                     sizes=[(s, s) for s in images], append_images=[images[s] for s in images if s != 256])
    render(big, 512).save(os.path.join(ASSETS, "icon.png"))
    print("wrote assets/drivesift.ico and assets/icon.png")


if __name__ == "__main__":
    main()
