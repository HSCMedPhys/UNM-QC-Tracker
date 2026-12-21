"""Render the analysed slice with ROIs drawn on it."""
from __future__ import annotations

from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw

from .analysis.common import ROI, window_for_display

COLORS = {"info": (0, 200, 255), "pass": (60, 220, 90), "warn": (255, 190, 0), "fail": (255, 70, 70)}
MAX_SIDE = 900
MIN_SIDE = 640


def render(img: np.ndarray, rois: list[ROI], path: Path) -> Path:
    disp = window_for_display(img)
    h, w = disp.shape
    scale = MAX_SIDE / max(h, w) if max(h, w) > MAX_SIDE else max(1.0, MIN_SIDE / max(h, w))
    im = Image.fromarray(disp).convert("RGB")
    if scale != 1:
        im = im.resize((int(w * scale), int(h * scale)), Image.Resampling.LANCZOS)
    d = ImageDraw.Draw(im)
    s = scale
    for r in rois:
        col = COLORS.get(r.status, COLORS["info"])
        if r.kind == "circle":
            d.ellipse([(r.col - r.radius) * s, (r.row - r.radius) * s,
                       (r.col + r.radius) * s, (r.row + r.radius) * s], outline=col, width=2)
            d.text(((r.col + r.radius) * s + 3, (r.row - r.radius) * s), r.label, fill=col)
        elif r.kind == "rect":
            d.rectangle([(r.col - r.width / 2) * s, (r.row - r.height / 2) * s,
                         (r.col + r.width / 2) * s, (r.row + r.height / 2) * s], outline=col, width=2)
            d.text(((r.col - r.width / 2) * s + 2, (r.row - r.height / 2) * s + 2), r.label, fill=col)
        elif r.kind == "line":
            d.line([(r.col * s, r.row * s), (r.col2 * s, r.row2 * s)], fill=col, width=2)
            d.text((r.col2 * s + 3, r.row2 * s + 3), r.label, fill=col)
        elif r.kind == "point":
            d.line([((r.col - 6) * s, r.row * s), ((r.col + 6) * s, r.row * s)], fill=col, width=2)
            d.line([(r.col * s, (r.row - 6) * s), (r.col * s, (r.row + 6) * s)], fill=col, width=2)
            d.text((r.col * s + 6, r.row * s + 6), r.label, fill=col)
    path.parent.mkdir(parents=True, exist_ok=True)
    im.save(path)
    return path
