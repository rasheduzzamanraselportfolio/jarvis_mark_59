"""gui/avatar_suite.py — the four-panel avatar suite (MARK LVII "VOICE INTERFACE").

One head, four ways of being drawn, in a 2x2 grid. The design is the spec in
core/avatar_suite/avatar_suite.json — colours, base transparency, animation
list, per-avatar overlays — and this module is what turns it into pixels:

    ┌───────────────┬───────────────┐
    │ Digital       │ Neon          │   wireframe : the LIVE head mesh from
    │ Wireframe     │ Hologram      │               core/avatar.py, glass lines
    ├───────────────┼───────────────┤               only. It lip-syncs.
    │ Particle-Dot  │ Synthetic     │   the other three: the supplied artwork
    │ Cloud         │ Android       │               (core/avatar_suite/*.png)
    └───────────────┴───────────────┘               with the motion drawn on top.

What moves means something, as everywhere else in the HUD: the jaw, the
alignment rings, the particle drift and the waveform all follow the same
smoothed audio level the rest of the window uses, and the muted state drains
the colour out of every panel.

Same ground rules as gui/reactor.py: software QPainter, no new dependency,
colours for the chrome come in as arguments (so the accent picker retints it),
and every per-frame cost is either cached or a handful of batched draw calls.
If anything here fails to load the HUD falls back to the animated face — see
HudCanvas — so the centre of the window is never empty.
"""
from __future__ import annotations

import json
import math
import random
from pathlib import Path

import numpy as np
from PyQt6.QtCore import QLineF, QPointF, QRectF, Qt
from PyQt6.QtGui import (QBrush, QColor, QLinearGradient, QPainter, QPen, QPixmap,
                         QPolygonF, QRadialGradient)

from gui.style import px_font, with_alpha

_DIR = Path(__file__).resolve().parent.parent / "core" / "avatar_suite"
_TAU = 2.0 * math.pi

# Used only if avatar_suite.json is missing or unreadable.
_DEFAULT_COLOURS = {
    "avatar_001_wireframe": "#00FFFF",
    "avatar_002_hologram": "#00CED1",
    "avatar_003_particles": "#FFA500",
    "avatar_004_android": "#32CD32",
}
_DEFAULT_GRID = list(_DEFAULT_COLOURS)
_DEFAULT_TILES = {
    "avatar_001_wireframe": {"source": "live_mesh", "image": "wireframe.png",
                             "labels": ["EYE ALIGNMENT", "MOUTH ALIGNMENT"]},
    "avatar_002_hologram": {"source": "image", "image": "hologram.png",
                            "labels": ["EYE ALIGNMENT"],
                            "landmarks": {"eye_l": [0.423, 0.395], "eye_r": [0.650, 0.395],
                                          "mouth": [0.530, 0.667]},
                            "forehead_scanners": [[0.335, 0.20], [0.735, 0.20]]},
    "avatar_003_particles": {"source": "image", "image": "particles.png",
                             "particles": "particles.npz", "labels": ["MOUTH ALIGNMENT"],
                             "landmarks": {"eye_l": [0.465, 0.410], "eye_r": [0.665, 0.410],
                                           "mouth": [0.585, 0.665]}},
    "avatar_004_android": {"source": "image", "image": "android.png",
                           "labels": ["MOUTH ALIGNMENT"],
                           "landmarks": {"eye_l": [0.420, 0.425], "eye_r": [0.653, 0.425],
                                         "mouth": [0.554, 0.653]},
                           "scope": [0.885, 0.125, 0.065]},
}


def _rate(dt: float, tau: float) -> float:
    return 1.0 - math.exp(-dt / tau)


def _load_spec() -> dict:
    try:
        return json.loads((_DIR / "avatar_suite.json").read_text(encoding="utf-8"))
    except Exception:
        return {}


def _alpha_of(text, default: float = 0.8) -> float:
    """'0.8 (Alpha channel)' -> 0.8."""
    try:
        return max(0.1, min(1.0, float(str(text).split()[0])))
    except Exception:
        return default


class AvatarSuite:
    """State + renderer. `step()` advances it, `paint()` draws a frame."""

    def __init__(self, avatar=None):
        spec = _load_spec()
        lay = spec.get("suite_layout", {}) or {}
        self._title = str(lay.get("title", "VOICE INTERFACE"))
        self._grid = list(lay.get("grid") or _DEFAULT_GRID)[:4]
        self._tiles = {**_DEFAULT_TILES, **(lay.get("tiles") or {})}
        self._names = {v.get("id"): v.get("name", "") for v in spec.get("avatar_variations", [])}
        self._colours = dict(_DEFAULT_COLOURS)
        for v in spec.get("avatar_variations", []):
            if v.get("id") and v.get("color"):
                self._colours[v["id"]] = v["color"]
        holo = spec.get("holographic_interface_parameters", {}) or {}
        self._alpha = _alpha_of(holo.get("base_transparency"))
        self._anims = set(holo.get("animation_types") or
                          ["Digital Glitch", "Scan Lines", "Particle Drift", "Wireframe Rotation"])
        self._avatar = avatar

        # artwork — any that fails to load just leaves its panel to the chrome
        self._pix: dict[str, QPixmap] = {}
        for t in self._tiles.values():
            name = t.get("image")
            if name and name not in self._pix:
                pm = QPixmap(str(_DIR / name))
                if not pm.isNull():
                    self._pix[name] = pm
        self._pts = None
        try:
            with np.load(_DIR / "particles.npz") as z:
                d = {k: z[k] for k in z.files}
            x, y = d["x"], d["y"]
            vx, vy = x - 0.57, y - 0.46
            n = np.maximum(np.hypot(vx, vy), 1e-4)
            d["dx"], d["dy"] = (vx / n).astype(np.float32), (vy / n).astype(np.float32)
            rgb = d["rgb"].astype(np.int16)
            d["cyan"] = rgb[:, 2] > rgb[:, 0]
            self._pts = d
        except Exception:
            self._pts = None

        self.ok = bool(self._pix) or avatar is not None

        self._t = 0.0
        self._amp = 0.0
        self._mouth = 0.0
        self._glow = 0.0
        self._speaking = False
        self._glitch_until = 0.0
        self._glitch_next = 2.5
        self._strips: list = []
        self._scan_key = None
        self._scan_pm: QPixmap | None = None

    # ── motion ────────────────────────────────────────────────────────────────
    def step(self, dt: float, amp: float, speaking: bool = False, muted: bool = False) -> None:
        dt = max(0.001, min(0.10, float(dt)))
        self._t += dt
        amp = 0.0 if muted else max(0.0, min(1.0, float(amp)))
        self._amp += (amp - self._amp) * _rate(dt, 0.05 if amp > self._amp else 0.20)
        self._glow += (amp - self._glow) * _rate(dt, 0.12)
        self._speaking = bool(speaking) and not muted
        # The live head already computes a lip-synced jaw; reuse it so the image
        # panels open and close in time with the mesh.
        target = getattr(self._avatar, "_mouth", None)
        if target is None:
            target = self._amp if self._speaking else 0.0
        self._mouth += (float(target) - self._mouth) * _rate(dt, 0.04)

        # digital glitch: short bursts a few seconds apart, more often when loud
        if self._t >= self._glitch_next and "Digital Glitch" in self._anims:
            self._glitch_until = self._t + 0.10 + 0.12 * random.random()
            self._strips = [(random.uniform(0.05, 0.9), random.uniform(0.012, 0.05),
                             random.uniform(-0.035, 0.035), random.choice((0, 1, 2)))
                            for _ in range(random.randint(2, 4))]
            self._glitch_next = self._t + (1.2 if self._speaking else 3.0) + 3.0 * random.random()

    # ── small drawing helpers ─────────────────────────────────────────────────
    @staticmethod
    def _fit(pm: QPixmap, r: QRectF) -> QRectF:
        s = min(r.width() / pm.width(), r.height() / pm.height())
        w, h = pm.width() * s, pm.height() * s
        return QRectF(r.center().x() - w / 2, r.center().y() - h / 2, w, h)

    @staticmethod
    def _brackets(p: QPainter, r: QRectF, col: QColor, ln: float, w: float = 1.4) -> None:
        p.setPen(QPen(col, w))
        for sx, sy, x, y in ((1, 1, r.left(), r.top()), (-1, 1, r.right(), r.top()),
                             (1, -1, r.left(), r.bottom()), (-1, -1, r.right(), r.bottom())):
            p.drawLine(QLineF(x, y, x + sx * ln, y))
            p.drawLine(QLineF(x, y, x, y + sy * ln))

    def _reticle(self, p: QPainter, x: float, y: float, rad: float, col: QColor,
                 pulse: float, rot: float) -> None:
        """Crosshair ring on a feature: it breathes with the voice and turns."""
        p.setBrush(Qt.BrushStyle.NoBrush)
        ring = rad * (1.0 + 0.30 * pulse)
        p.setPen(QPen(with_alpha(col, 0.35 + 0.5 * pulse), 1.2))
        p.drawEllipse(QPointF(x, y), ring, ring)
        p.setPen(QPen(with_alpha(col, 0.85), 1.3))
        for k in range(4):
            a = rot + k * math.pi / 2
            ca, sa = math.cos(a), math.sin(a)
            p.drawLine(QLineF(x + ca * rad * 0.55, y + sa * rad * 0.55,
                              x + ca * rad * 1.45, y + sa * rad * 1.45))
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QBrush(with_alpha(col, 0.9)))
        p.drawEllipse(QPointF(x, y), 1.6, 1.6)

    def _mouth_mark(self, p: QPainter, x: float, y: float, half_w: float, col: QColor,
                    opening: float) -> None:
        """Lip-line bar with end ticks that spread as the mouth opens."""
        p.setPen(QPen(with_alpha(col, 0.9), 1.4))
        p.drawLine(QLineF(x - half_w, y, x + half_w, y))
        gap = half_w * (0.10 + 0.55 * opening)
        for sx in (-1, 1):
            p.drawLine(QLineF(x + sx * half_w, y - gap, x + sx * half_w, y + gap))
        p.setPen(QPen(with_alpha(col, 0.55), 1.0))
        p.drawLine(QLineF(x, y - gap * 1.5, x, y + gap * 1.5))

    def _callout(self, p: QPainter, text: str, ax: float, ay: float, tile: QRectF,
                 col: QColor, u: float) -> None:
        """Label hung off a feature by a leader line, running out to the tile's
        right edge — the 'EYE ALIGNMENT' / 'MOUTH ALIGNMENT' tags."""
        edge = tile.right() - 8 * u
        kx = min(edge - 40 * u, ax + 34 * u)
        p.setPen(QPen(with_alpha(col, 0.55), 1.0))
        p.drawLine(QLineF(ax, ay, kx, ay - 12 * u))
        p.drawLine(QLineF(kx, ay - 12 * u, edge, ay - 12 * u))
        p.setFont(px_font(max(8, 8.5 * u), mono=True, spacing=1.0))
        p.setPen(QPen(with_alpha(col, 0.9)))
        p.drawText(QRectF(tile.left(), ay - 12 * u - 13 * u, edge - tile.left(), 12 * u),
                   Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignBottom, text)

    def _scanlines(self, w: int, h: int) -> QPixmap:
        key = (w, h)
        if key != self._scan_key or self._scan_pm is None:
            pm = QPixmap(max(1, w), max(1, h))
            pm.fill(Qt.GlobalColor.transparent)
            q = QPainter(pm)
            q.setPen(QPen(QColor(0, 0, 0, 52), 1))
            for y in range(0, h, 3):
                q.drawLine(0, y, w, y)
            q.end()
            self._scan_pm, self._scan_key = pm, key
        return self._scan_pm

    def _sweep(self, p: QPainter, r: QRectF, col: QColor, speed: float, alpha: float) -> None:
        """A soft bright band travelling down the panel."""
        y = r.top() + ((self._t * speed) % 1.3 - 0.15) * r.height()
        g = QLinearGradient(0, y - 18, 0, y + 18)
        g.setColorAt(0.0, with_alpha(col, 0.0))
        g.setColorAt(0.5, with_alpha(col, alpha))
        g.setColorAt(1.0, with_alpha(col, 0.0))
        p.fillRect(QRectF(r.left(), y - 18, r.width(), 36), QBrush(g))

    # ── one panel each ────────────────────────────────────────────────────────
    def _tile_wireframe(self, p, r, col, bg, muted, tile, u):
        av = self._avatar
        pm = self._pix.get(tile.get("image", ""))
        live = False
        if av is not None:
            keep = (av.shaded, av.photo)
            p.save()
            try:
                av.shaded, av.photo = False, False
                rr = min(r.width() * 0.40, r.height() / (av.SPAN + 0.10))
                cy = r.top() + (r.height() - av.SPAN * rr) / 2.0 + rr
                p.setClipRect(r)
                av.paint(p, r.center().x(), cy, rr, col, col, bg)
                live = bool(av.feature_px)
            except Exception:
                live = False
            finally:
                av.shaded, av.photo = keep
                p.restore()
        if not live and pm is not None:
            p.setOpacity(self._alpha if not muted else 0.4)
            p.drawPixmap(self._fit(pm, r), pm, QRectF(pm.rect()))
            p.setOpacity(1.0)
            return
        fp = av.feature_px if av is not None else {}
        el, er, mo = fp.get("eye_l"), fp.get("eye_r"), fp.get("mouth")
        if not (el and er and mo):
            return
        pulse = min(1.0, self._amp * 1.6)
        gap = abs(er[0] - el[0])
        # spectacles — the supplied artwork wears them, so the mesh does too
        lw, lh = gap * 0.74, gap * 0.50
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.setPen(QPen(with_alpha(col, 0.75), 1.3))
        for e in (el, er):
            p.drawRoundedRect(QRectF(e[0] - lw / 2, e[1] - lh / 2, lw, lh), lh * 0.28, lh * 0.28)
        p.drawLine(QLineF(el[0] + lw / 2, el[1] - lh * 0.12, er[0] - lw / 2, er[1] - lh * 0.12))
        for e, s in ((el, -1), (er, 1)):
            p.drawLine(QLineF(e[0] + s * lw / 2, e[1] - lh * 0.1, e[0] + s * lw * 0.95, e[1] - lh * 0.2))
        rot = self._t * 0.6
        for e in (el, er):
            self._reticle(p, e[0], e[1], gap * 0.16, col, pulse, rot)
        self._mouth_mark(p, mo[0], mo[1], gap * 0.30, col, self._mouth)
        # depth-map bars down the left edge, as in the artwork
        bx, bw = r.left() + 16 * u, 5 * u
        base, hmax = r.bottom() - 40 * u, r.height() * 0.22
        for k in range(4):
            lvl = 0.35 + 0.35 * math.sin(self._t * (0.9 + 0.35 * k) + k) ** 2 + 0.3 * self._glow
            p.setPen(QPen(with_alpha(col, 0.25), 1.0))
            p.drawRect(QRectF(bx + k * 11 * u, base - hmax, bw, hmax))
            p.fillRect(QRectF(bx + k * 11 * u, base - hmax * min(1.0, lvl), bw, hmax * min(1.0, lvl)),
                       with_alpha(col, 0.8))
        for text in tile.get("labels", []):
            if "EYE" in text:
                self._callout(p, text, er[0] + gap * 0.5, er[1], r, col, u)
            elif "MOUTH" in text:
                self._callout(p, text, mo[0] + gap * 0.32, mo[1], r, col, u)

    def _tile_image(self, p, r, col, muted, tile, u, name):
        pm = self._pix.get(tile.get("image", ""))
        if pm is None:
            return
        ir = self._fit(pm, r)
        src = QRectF(pm.rect())
        base_a = self._alpha if name.endswith("hologram") else 0.95
        flick = 1.0 + (0.05 * math.sin(self._t * 23.0) if name.endswith("hologram") else 0.0)
        p.save()
        p.setClipRect(r)
        p.setOpacity(min(1.0, base_a * flick) * (0.45 if muted else 1.0))
        p.drawPixmap(ir, pm, src)
        p.setOpacity(1.0)

        lm = tile.get("landmarks") or {}

        def at(key):
            v = lm.get(key)
            return (ir.left() + v[0] * ir.width(), ir.top() + v[1] * ir.height()) if v else None

        el, er, mo = at("eye_l"), at("eye_r"), at("mouth")
        pulse = min(1.0, self._amp * 1.6)

        if name.endswith("hologram"):
            if "Scan Lines" in self._anims:
                p.drawPixmap(ir.topLeft(), self._scanlines(int(ir.width()), int(ir.height())))
                self._sweep(p, ir, col, 0.22, 0.10 + 0.10 * self._glow)
            if self._t < self._glitch_until:
                tints = (QColor(170, 90, 255), QColor(0, 255, 255), QColor(255, 120, 60))
                for fy, fh, dx, ti in self._strips:
                    dst = QRectF(ir.left() + dx * ir.width(), ir.top() + fy * ir.height(),
                                 ir.width(), fh * ir.height())
                    p.drawPixmap(dst, pm, QRectF(0, fy * pm.height(), pm.width(), fh * pm.height()))
                    p.fillRect(QRectF(ir.left(), dst.top(), ir.width(), max(1.0, 1.4 * u)),
                               with_alpha(tints[ti], 0.35))
            # forehead data scanners: hex bezel with a sweeping arc
            for fx, fy in tile.get("forehead_scanners") or []:
                x, y, s = ir.left() + fx * ir.width(), ir.top() + fy * ir.height(), 15 * u
                hexa = QPolygonF([QPointF(x + s * math.cos(k * math.pi / 3 + math.pi / 6),
                                          y + s * math.sin(k * math.pi / 3 + math.pi / 6))
                                  for k in range(6)])
                p.setBrush(Qt.BrushStyle.NoBrush)
                p.setPen(QPen(with_alpha(col, 0.55 + 0.3 * pulse), 1.2))
                p.drawPolygon(hexa)
                p.setPen(QPen(with_alpha(col, 0.9), 1.6))
                p.drawArc(QRectF(x - s * 0.62, y - s * 0.62, s * 1.24, s * 1.24),
                          int((self._t * 140) % 360 * 16), 100 * 16)

        elif name.endswith("particles"):
            self._draw_particles(p, ir, col, tile)

        elif name.endswith("android"):
            self._sweep(p, ir, col, 0.16, 0.07 + 0.08 * self._glow)
            sc = tile.get("scope")
            if sc:
                x, y, s = ir.left() + sc[0] * ir.width(), ir.top() + sc[1] * ir.height(), sc[2] * ir.width()
                p.setBrush(Qt.BrushStyle.NoBrush)
                for k, (rad, sp, span) in enumerate(((1.0, 70, 80), (0.72, -110, 120), (0.46, 180, 60))):
                    p.setPen(QPen(with_alpha(col, 0.85 - 0.15 * k), 1.5))
                    p.drawArc(QRectF(x - s * rad, y - s * rad, s * rad * 2, s * rad * 2),
                              int((self._t * sp + k * 90) % 360 * 16), span * 16)
                p.setPen(QPen(with_alpha(col, 0.35), 1.0))
                p.drawEllipse(QPointF(x, y), s * 1.12, s * 1.12)

        rot = self._t * (0.5 if not name.endswith("android") else -0.4)
        rad = ir.width() * 0.045
        for e in (el, er):
            if e:
                self._reticle(p, e[0], e[1], rad, col, pulse, rot)
        if mo:
            self._mouth_mark(p, mo[0], mo[1], ir.width() * 0.085, col, self._mouth)
        for text in tile.get("labels", []):
            anchor = er if "EYE" in text else mo
            if anchor:
                self._callout(p, text, anchor[0] + ir.width() * 0.06, anchor[1] + 6 * u, r, col, u)
        p.restore()

    def _draw_particles(self, p, ir: QRectF, col: QColor, tile) -> None:
        P = self._pts
        if P is None or "Particle Drift" not in self._anims:
            return
        t, amp = self._t, self._amp
        u = (t * 0.10 * P["speed"] + P["phase"] / _TAU) % 1.0
        loose = P["loose"]
        out = loose * u * (0.06 + 0.16 * amp)
        wob = 0.004 * (0.4 + 2.0 * amp) * np.sin(t * 1.7 * P["speed"] + P["phase"])
        x = P["x"] + P["dx"] * out + wob
        y = P["y"] + P["dy"] * out - 0.02 * loose * u + wob * 0.7
        shimmer = 0.5 + 0.5 * np.sin(t * 2.2 * P["speed"] + P["phase"] * 3.0)
        fade = np.where(loose > 0.2, (1.0 - u) * (0.35 + 0.65 * loose), 0.55 * shimmer)
        fade = np.clip(fade * (0.75 + 0.5 * amp), 0.0, 1.0)
        lvl = np.minimum((fade * 3.0).astype(np.int8), 2)
        px = (ir.left() + x * ir.width()).tolist()
        py = (ir.top() + y * ir.height()).tolist()
        for cyan, colour in ((True, QColor(60, 230, 255)), (False, QColor(255, 165, 0))):
            sel = P["cyan"] == cyan
            for k in range(3):
                idx = np.flatnonzero(sel & (lvl == k) & (fade > 0.06)).tolist()
                if not idx:
                    continue
                pen = QPen(with_alpha(colour, 0.30 + 0.30 * k), max(1.2, ir.width() * 0.006 * (1 + k * 0.5)))
                pen.setCapStyle(Qt.PenCapStyle.RoundCap)
                p.setPen(pen)
                p.drawPoints(QPolygonF([QPointF(px[i], py[i]) for i in idx]))
        # waveform along the bottom: the "Audio Waveform (Bottom)" overlay
        n, y0 = 64, ir.bottom() - ir.height() * 0.085
        x0, w = ir.left() + ir.width() * 0.10, ir.width() * 0.80
        pts = []
        for i in range(n):
            f = i / (n - 1)
            env = math.sin(f * math.pi) ** 0.8
            v = (0.10 + 0.9 * amp) * env * math.sin(t * 9.0 + f * 22.0) * math.cos(t * 3.1 + f * 7.0)
            pts.append(QPointF(x0 + f * w, y0 + v * ir.height() * 0.07))
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.setPen(QPen(with_alpha(QColor(50, 205, 50), 0.85), 1.5))
        p.drawPolyline(QPolygonF(pts))

    # ── frame ─────────────────────────────────────────────────────────────────
    def paint(self, p: QPainter, rect: QRectF, main: QColor, acc: QColor, bg: QColor,
              muted: bool = False) -> None:
        p.save()
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        u = max(0.6, min(1.6, rect.width() / 840.0))

        head = 16.0 * u
        p.setFont(px_font(max(8, 9.5 * u), mono=True, spacing=2.0))
        p.setPen(QPen(with_alpha(main, 0.75)))
        p.drawText(QRectF(rect.left() + 4, rect.top(), rect.width() * 0.6, head),
                   Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, self._title)
        body = QRectF(rect.left(), rect.top() + head, rect.width(), rect.height() - head)
        self._brackets(p, body, with_alpha(main, 0.55), 14 * u)

        gap = 4.0 * u
        tw, th = (body.width() - gap) / 2.0 - 2 * gap, (body.height() - gap) / 2.0 - 2 * gap
        for i, key in enumerate(self._grid):
            cx0 = body.left() + gap * 2 + (i % 2) * (tw + gap * 2 + gap)
            cy0 = body.top() + gap * 2 + (i // 2) * (th + gap * 2 + gap)
            r = QRectF(cx0, cy0, tw, th)
            tile = self._tiles.get(key, {})
            col = QColor("#7a8a90" if muted else self._colours.get(key, "#00FFFF"))
            p.save()
            if tile.get("source") == "live_mesh":
                self._tile_wireframe(p, r, col, bg, muted, tile, u)
            else:
                self._tile_image(p, r, col, muted, tile, u, key)
            p.restore()
            self._brackets(p, r, with_alpha(col, 0.50), 9 * u, 1.1)
        p.restore()
