"""tools/build_avatar_assets.py — bake the artwork the avatar suite draws on.

Run it once after changing anything in tools/avatar_src/:

    python tools/build_avatar_assets.py            # writes core/avatar_suite/*
    python tools/build_avatar_assets.py --debug out_dir   # + landmark overlays

The four source crops were rendered as a finished HUD screenshot, so they carry
UI text that the live HUD now draws itself ("LISTE", "EYE ALIGN", a frozen
waveform). Left in, every live label would appear twice. This script

  1. inpaints those baked-in strips away,
  2. feathers each image's edge into transparency, so the art melts into the
     HUD background instead of sitting in a visible rectangle, and
  3. samples the particle portrait into a point cloud (particles.npz) that the
     renderer can move — the picture is the still, the cloud is the motion.

Needs only OpenCV and numpy, both already in requirements.txt. It is a
build-time tool; the app itself never imports it.
"""
from __future__ import annotations

import sys
from pathlib import Path

import cv2
import numpy as np

HERE = Path(__file__).resolve().parent
SRC = HERE / "avatar_src"
OUT = HERE.parent / "core" / "avatar_suite"

# Baked-in text and frozen widgets to remove, as (x0, y0, x1, y1) fractions of
# each image. Measured on the 4 supplied crops.
CLEAN = {
    "particles": [(0.80, 0.78, 1.00, 0.88), (0.40, 0.89, 1.00, 1.00), (0.55, 0.00, 1.00, 0.045)],
    "hologram":  [(0.00, 0.88, 0.40, 1.00)],
    "android":   [(0.00, 0.78, 0.15, 0.87), (0.00, 0.88, 0.60, 0.98), (0.00, 0.00, 0.40, 0.035)],
    "wireframe": [(0.86, 0.14, 1.00, 0.30), (0.86, 0.42, 1.00, 0.56),
                  (0.78, 0.90, 1.00, 1.00), (0.80, 0.00, 1.00, 0.03), (0.00, 0.00, 0.06, 0.03)],
}

# Where the eyes and mouth sit in each crop, as fractions (x, y). The renderer
# pulses its alignment rings on these. Mirrored in avatar_suite.json.
LANDMARKS = {
    "particles": {"eye_l": (0.465, 0.410), "eye_r": (0.665, 0.410), "mouth": (0.585, 0.665)},
    "hologram":  {"eye_l": (0.423, 0.395), "eye_r": (0.650, 0.395), "mouth": (0.530, 0.667)},
    "android":   {"eye_l": (0.420, 0.425), "eye_r": (0.653, 0.425), "mouth": (0.554, 0.653)},
}

FEATHER = 0.085          # edge fade, as a fraction of the shorter side
PARTICLES = 2200


def _smooth(t: np.ndarray) -> np.ndarray:
    t = np.clip(t, 0.0, 1.0)
    return t * t * (3.0 - 2.0 * t)


def clean(img: np.ndarray, rects) -> np.ndarray:
    h, w = img.shape[:2]
    mask = np.zeros((h, w), np.uint8)
    for x0, y0, x1, y1 in rects:
        mask[int(y0 * h):int(np.ceil(y1 * h)), int(x0 * w):int(np.ceil(x1 * w))] = 255
    mask = cv2.dilate(mask, np.ones((3, 3), np.uint8))
    return cv2.inpaint(img, mask, 4, cv2.INPAINT_TELEA)


def feather(img: np.ndarray) -> np.ndarray:
    h, w = img.shape[:2]
    f = max(2.0, FEATHER * min(h, w))
    ys = np.arange(h, dtype=np.float32)[:, None]
    xs = np.arange(w, dtype=np.float32)[None, :]
    d = np.minimum(np.minimum(xs, w - 1 - xs), np.minimum(ys, h - 1 - ys))
    alpha = (_smooth(d / f) * 255.0).astype(np.uint8)
    return np.dstack([img, alpha])


def sample_particles(img: np.ndarray, n: int) -> dict:
    h, w = img.shape[:2]
    rgb = img[:, :, ::-1].astype(np.float32) / 255.0
    lum = rgb.mean(axis=2)
    weight = np.clip(lum - 0.16, 0.0, None) ** 1.5
    weight /= weight.sum()
    rng = np.random.default_rng(57)
    idx = rng.choice(weight.size, size=n, replace=False, p=weight.ravel())
    ys, xs = np.divmod(idx, w)
    x = (xs + rng.uniform(-0.5, 0.5, n)) / w
    y = (ys + rng.uniform(-0.5, 0.5, n)) / h
    col = (rgb[ys, xs] * 255.0).astype(np.uint8)
    br = lum[ys, xs]
    # How loose a particle is: the further from the middle of the face, the more
    # it is allowed to drift away and re-form. The core of the face stays put.
    d = np.hypot((x - 0.57) / 0.34, (y - 0.46) / 0.46)
    loose = np.clip((d - 0.55) / 0.7, 0.0, 1.0)
    return {
        "x": x.astype(np.float32), "y": y.astype(np.float32), "rgb": col,
        "size": (0.8 + 1.6 * np.clip(br * 1.4, 0, 1)).astype(np.float32),
        "phase": rng.uniform(0, 2 * np.pi, n).astype(np.float32),
        "loose": loose.astype(np.float32),
        "speed": rng.uniform(0.35, 1.0, n).astype(np.float32),
    }


def main(argv: list[str]) -> int:
    OUT.mkdir(parents=True, exist_ok=True)
    dbg = Path(argv[argv.index("--debug") + 1]) if "--debug" in argv else None
    if dbg:
        dbg.mkdir(parents=True, exist_ok=True)
    for name, rects in CLEAN.items():
        src = cv2.imread(str(SRC / f"{name}.png"), cv2.IMREAD_COLOR)
        if src is None:
            print(f"missing {SRC / (name + '.png')}")
            return 1
        cleaned = clean(src, rects)
        cv2.imwrite(str(OUT / f"{name}.png"), feather(cleaned))
        if name == "particles":
            np.savez_compressed(OUT / "particles.npz", **sample_particles(cleaned, PARTICLES))
        if dbg:
            vis = cv2.resize(cleaned, None, fx=3, fy=3, interpolation=cv2.INTER_CUBIC)
            for key, (fx, fy) in LANDMARKS.get(name, {}).items():
                c = (int(fx * vis.shape[1]), int(fy * vis.shape[0]))
                cv2.circle(vis, c, 14, (0, 0, 255), 2)
                cv2.putText(vis, key, (c[0] + 16, c[1]), cv2.FONT_HERSHEY_SIMPLEX, 0.6, (0, 255, 255), 1)
            cv2.imwrite(str(dbg / f"{name}_debug.png"), vis)
        print(f"{name:10s} ok")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
