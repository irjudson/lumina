"""Synthetic images for duplicate tests: bases, changed copies, hard negatives.

Everything is drawn from seeds; no photograph is used.
"""

from __future__ import annotations

import io
import random
from dataclasses import dataclass
from typing import List, Optional, Tuple

from PIL import Image, ImageDraw, ImageEnhance, ImageFilter


@dataclass
class Item:
    key: str
    base: Optional[int]  # base image id; None for unrelated images
    kind: str  # "base", one of the visual kinds, or "negative"
    img: Image.Image
    crop_box: Optional[Tuple[float, float, float, float]] = None


def _shapes(rnd: random.Random, w: int, h: int, n: int):
    out = []
    for _ in range(n):
        x0, y0 = rnd.uniform(-0.1, 0.9) * w, rnd.uniform(-0.1, 0.9) * h
        sw, sh = rnd.uniform(0.05, 0.35) * w, rnd.uniform(0.05, 0.35) * h
        col = tuple(rnd.randrange(256) for _ in range(3))
        out.append((rnd.choice(["ellipse", "rect", "line"]), x0, y0, sw, sh, col))
    return out


def draw(seed: int, w: int = 800, h: int = 600, move: bool = False, shift=(0, 0)):
    """A structured scene with a subject on top.  ``move`` shifts the subject by
    a fifth of the frame (a burst-like frame); ``shift`` pans the view over a
    larger canvas."""
    rnd = random.Random(seed)
    W, H = w + 400, h + 300
    top = tuple(rnd.randrange(256) for _ in range(3))
    bot = tuple(rnd.randrange(256) for _ in range(3))
    img = Image.new("RGB", (W, H))
    d = ImageDraw.Draw(img)
    for y in range(H):
        t = y / H
        d.line(
            [(0, y), (W, y)], fill=tuple(int(a + (b - a) * t) for a, b in zip(top, bot))
        )
    shapes = _shapes(rnd, W, H, 40)
    for k, x0, y0, sw, sh, col in shapes:
        box = [x0, y0, x0 + sw, y0 + sh]
        if k == "ellipse":
            d.ellipse(box, fill=col)
        elif k == "rect":
            d.rectangle(box, fill=col)
        else:
            d.line(box, fill=col, width=max(int(sw / 20), 3))
    # the subject: visible, on top, 12 % of the frame
    sx = 200 + rnd.uniform(0.15, 0.6) * w + (0.2 * w if move else 0)
    sy = 150 + rnd.uniform(0.2, 0.7) * h
    col = tuple(rnd.randrange(256) for _ in range(3))
    d.ellipse(
        [sx, sy, sx + 0.12 * w, sy + 0.16 * h], fill=col, outline=(0, 0, 0), width=4
    )
    img = img.filter(ImageFilter.GaussianBlur(1.2))
    x, y = 200 + shift[0], 150 + shift[1]
    return img.crop((x, y, x + w, y + h))


def _jpeg(img: Image.Image, q: int) -> Image.Image:
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=q)
    buf.seek(0)
    return Image.open(buf).convert("RGB")


def _gamma(img: Image.Image, g: float) -> Image.Image:
    lut = [int(255 * ((i / 255) ** g)) for i in range(256)] * 3
    return img.point(lut)


def build(n_bases: int = 24, seed: int = 7) -> List[Item]:
    rnd = random.Random(seed)
    items: List[Item] = []
    for b in range(n_bases):
        w, h = rnd.choice([(800, 600), (600, 800), (900, 600), (640, 640)])
        base = draw(1000 + b, w, h)
        items.append(Item(f"b{b}", b, "base", base))
        v = b % 4  # vary which copies each base gets, to keep the set mixed
        items.append(
            Item(
                f"b{b}-scale",
                b,
                "rescale",
                base.resize(
                    (w // (2 + v % 2), h // (2 + v % 2)), Image.Resampling.LANCZOS
                ),
            )
        )
        items.append(
            Item(f"b{b}-jpeg", b, "reencode", _jpeg(base, [40, 60, 75, 90][v]))
        )
        rot = [
            Image.Transpose.ROTATE_90,
            Image.Transpose.ROTATE_180,
            Image.Transpose.ROTATE_270,
            Image.Transpose.FLIP_LEFT_RIGHT,
        ][v]
        items.append(Item(f"b{b}-rot", b, "rotate_flip", base.transpose(rot)))
        colour = [
            lambda im: ImageEnhance.Brightness(im).enhance(1.3),
            lambda im: _gamma(im, 0.6),
            lambda im: ImageEnhance.Color(im).enhance(0.3),
            lambda im: ImageEnhance.Contrast(im).enhance(1.4),
        ][v]
        items.append(Item(f"b{b}-colour", b, "colour_exposure", colour(base)))
        cw, ch = rnd.uniform(0.55, 0.85), rnd.uniform(0.55, 0.85)
        cx, cy = rnd.uniform(0, 1 - cw), rnd.uniform(0, 1 - ch)
        crop = base.crop(
            (int(cx * w), int(cy * h), int((cx + cw) * w), int((cy + ch) * h))
        )
        if v % 2:
            crop = crop.resize((crop.width * 2 // 3, crop.height * 2 // 3))
        items.append(Item(f"b{b}-crop", b, "crop", crop, (cx, cy, cw, ch)))
        # hard negatives: a burst-like frame and a panned view of the same scene
        items.append(
            Item(f"n{b}-burst", None, "negative", draw(1000 + b, w, h, move=True))
        )
        items.append(
            Item(f"n{b}-pan", None, "negative", draw(1000 + b, w, h, shift=(180, 120)))
        )
    # flat and near-flat images
    for i in range(4):
        col = (40 * i + 20, 90, 200 - 30 * i)
        items.append(
            Item(f"flat{i}", None, "negative", Image.new("RGB", (800, 600), col))
        )
    return items
