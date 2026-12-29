"""The same image, changed: find and label rescaled, re-encoded, rotated or
flipped, colour- or exposure-edited and cropped copies.

Pillow + NumPy (>= 2.0) only; no lumina imports.  Two stages:

1. Candidates (cheap, for recall).  Each image gets a fingerprint: a 64-bit
   DCT perceptual hash (pHash) of each of its 8 rotations/flips, and a
   blurrier pHash of each of len(WINDOWS) sub-windows for crop lookup.
   Pairs whose hashes lie within a Hamming threshold become candidates.  A
   hash never decides a match.
2. Verification (for precision).  Each candidate is aligned (rotation/flip,
   or a crop box found by template matching at every scale and position)
   and compared on small grey images.  Pixels are rank-normalized, so any
   monotonic tone change (brightness, contrast, gamma) cancels.  The frame
   is cut into GRID x GRID blocks: the typical block must agree and no block
   may stand out, so a moved subject, another burst frame or a panned view
   is rejected.  Kinds are labelled only after alignment.

Capture time, colour histograms and learned embeddings are not used: the
brief for this work reports that they matched different photos.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, Hashable, Iterator, List, Optional, Sequence, Tuple

import numpy as np
from PIL import Image

WORK = 256  # long side of the working image
CMP = 160  # long side used for pixel comparison
SEARCH = 64  # long side used while searching a crop window
GRID = 16  # blocks per side in the local check
HASH_N = 32  # pHash input size
WINDOW_SIZES = (0.55, 0.65, 0.75, 0.85)
WINDOW_POSITIONS = 4  # per axis
WINDOW_HASH_N = (
    16  # blurrier hash: tolerates the window grid missing a crop by a little
)

FULL_THRESHOLD = 14  # bits of 64, candidate stage only
WINDOW_THRESHOLD = 14
MIN_STD = 6.0  # grey levels: flatter images carry too little structure to match
NCC_MIN = 0.85  # correlation of the best crop box found
MEDIAN_MAX = 0.10  # typical block difference, in rank units (0..1)
EXCESS_MAX = 0.16  # worst block minus typical block: a local change
CLIP_LO, CLIP_HI = 12, 243  # grey levels treated as clipped (resizing smears clipping)

KINDS = ("rescale", "reencode", "rotate_flip", "colour_exposure", "crop")
TRANSFORM_NAMES = (
    "none",
    "rot90",
    "rot180",
    "rot270",
    "flip",
    "flip+rot90",
    "flip+rot180",
    "flip+rot270",
)


def _windows() -> List[Tuple[float, float, float, float]]:
    out = []
    for sw in WINDOW_SIZES:
        for sh in WINDOW_SIZES:
            for i in range(WINDOW_POSITIONS):
                for j in range(WINDOW_POSITIONS):
                    ox = (1 - sw) * i / (WINDOW_POSITIONS - 1)
                    oy = (1 - sh) * j / (WINDOW_POSITIONS - 1)
                    out.append((sw, sh, ox, oy))
    return out


WINDOWS = _windows()  # (width, height, x0, y0) as fractions of the frame


# --------------------------------------------------------------------------
# Pixels
# --------------------------------------------------------------------------


def working_image(img: Image.Image) -> np.ndarray:
    """RGB uint8 array, long side at most WORK.  The caller applies EXIF orientation."""
    im = img.convert("RGB")
    im.thumbnail((WORK, WORK), Image.Resampling.LANCZOS)
    return np.asarray(im, dtype=np.uint8)


def apply_t(a: np.ndarray, t: int) -> np.ndarray:
    """Transform t of the dihedral group: flip left-right when t >= 4, then rotate 90° x (t % 4)."""
    if t >= 4:
        a = a[:, ::-1]
    return np.rot90(a, t % 4)


def _grey(rgb: np.ndarray) -> np.ndarray:
    return rgb.astype(np.float32) @ np.array([0.299, 0.587, 0.114], np.float32)


def _resize(a: np.ndarray, w: int, h: int) -> np.ndarray:
    im = Image.fromarray(a.astype(np.float32))  # float32 -> mode "F"
    return np.asarray(im.resize((max(w, 1), max(h, 1)), Image.Resampling.BILINEAR))


def _dct_matrix(n: int) -> np.ndarray:
    k = np.arange(n)[:, None]
    i = np.arange(n)[None, :]
    m = np.cos(np.pi * (2 * i + 1) * k / (2 * n)) * np.sqrt(2.0 / n)
    m[0] /= np.sqrt(2.0)
    return m.astype(np.float32)


_DCT = _dct_matrix(HASH_N)


_DCT16 = _dct_matrix(WINDOW_HASH_N)


def phash(grey: np.ndarray, n: int = HASH_N) -> int:
    """64-bit pHash of a grey array (any shape), from an n x n reduction."""
    small = _resize(grey, n, n)
    d = _DCT if n == HASH_N else (_DCT16 if n == WINDOW_HASH_N else _dct_matrix(n))
    coef = (d @ small @ d.T)[:8, :8].flatten()
    med = np.median(coef[1:])
    bits = 0
    for c in coef:
        bits = (bits << 1) | int(c > med)
    return bits


# --------------------------------------------------------------------------
# Fingerprints
# --------------------------------------------------------------------------


@dataclass
class Fingerprint:
    width: int  # pixels of the original file
    height: int
    ph: List[int]  # pHash of transform t of the image, t = 0..7
    win: List[int]  # window pHash (WINDOW_HASH_N) of each of WINDOWS
    ph16: int = 0  # whole frame at WINDOW_HASH_N, to look a crop up among windows
    flat: bool = False

    def to_json(self) -> Dict:
        return {
            "w": self.width,
            "h": self.height,
            "ph": [f"{x:016x}" for x in self.ph],
            "win": [f"{x:016x}" for x in self.win],
            "ph16": f"{self.ph16:016x}",
            "flat": self.flat,
        }

    @classmethod
    def from_json(cls, d: Dict) -> "Fingerprint":
        return cls(
            d["w"],
            d["h"],
            [int(x, 16) for x in d["ph"]],
            [int(x, 16) for x in d["win"]],
            int(d.get("ph16", "0"), 16),
            bool(d.get("flat")),
        )


def fingerprint(rgb: np.ndarray, width: int, height: int) -> Fingerprint:
    """Fingerprint of a working image (see working_image) of a width x height file."""
    g = _grey(rgb)
    small = _resize(g, HASH_N, HASH_N)
    ph = [phash(apply_t(small, t)) for t in range(8)]
    ph16 = phash(g, WINDOW_HASH_N)
    h, w = g.shape
    win = []
    for sw, sh, ox, oy in WINDOWS:
        x0, y0 = int(round(ox * w)), int(round(oy * h))
        x1, y1 = x0 + max(int(round(sw * w)), 1), y0 + max(int(round(sh * h)), 1)
        win.append(phash(g[y0:y1, x0:x1], WINDOW_HASH_N))
    return Fingerprint(width, height, ph, win, ph16, flat=float(g.std()) < MIN_STD)


# --------------------------------------------------------------------------
# Candidates
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class Candidate:
    a: Hashable  # the larger / containing image
    b: Hashable
    mode: str  # "full": b ~ transform t of a;  "window": b ~ window w of a
    t: int = 0
    w: int = -1
    distance: int = 0


def _popcount(x: np.ndarray) -> np.ndarray:
    return np.bitwise_count(x)


def candidates(
    fps: Dict[Hashable, Fingerprint],
    full_threshold: int = FULL_THRESHOLD,
    window_threshold: int = WINDOW_THRESHOLD,
) -> Iterator[Candidate]:
    """Yield candidate pairs, each once, by vectorized Hamming search.

    Cost is O(n^2) word operations (n = images), done in NumPy: 8 n^2 for
    full frames and len(WINDOWS) n^2 (256 n^2) for windows.
    """
    keys = [k for k, f in fps.items() if not f.flat]
    if len(keys) < 2:
        return
    ph0 = np.array([fps[k].ph[0] for k in keys], dtype=np.uint64)
    win = np.array([fps[k].win for k in keys], dtype=np.uint64)  # n x len(WINDOWS)
    area = np.array([fps[k].width * fps[k].height for k in keys], dtype=np.float64)
    seen = set()
    seen_win = set()
    for i, k in enumerate(keys):
        # full frame: j's untransformed hash vs i's transform t
        best: Dict[int, Tuple[int, int]] = {}
        for t in range(8):
            d = _popcount(ph0 ^ np.uint64(fps[k].ph[t]))
            for j in np.nonzero(d <= full_threshold)[0].tolist():
                if j != i and (j not in best or d[j] < best[j][0]):
                    best[j] = (int(d[j]), t)
        for j, (dist, t) in best.items():
            pair = (min(i, j), max(i, j))
            if pair in seen:
                continue
            seen.add(pair)
            if area[i] >= area[j]:
                yield Candidate(k, keys[j], "full", t=t, distance=dist)
            else:  # express it from the larger image: inverse transform
                yield Candidate(keys[j], k, "full", t=_inverse(t), distance=dist)
        # windows: is i a crop of j?
        d = _popcount(win ^ np.uint64(fps[k].ph16))  # n x windows
        rows, cols = np.nonzero(d <= window_threshold)
        hits: Dict[int, Tuple[int, int]] = {}
        for j, w in zip(rows.tolist(), cols.tolist()):
            if j == i or area[j] < area[i] * 0.2:
                continue
            if j not in hits or d[j, w] < hits[j][0]:
                hits[j] = (int(d[j, w]), w)
        for j, (dist, w) in hits.items():
            if (j, i) in seen_win:
                continue
            seen_win.add((j, i))
            yield Candidate(keys[j], k, "window", w=w, distance=dist)


def _inverse(t: int) -> int:
    if t >= 4:
        return t  # flips composed with rotation are their own inverse
    return (4 - t) % 4


# --------------------------------------------------------------------------
# Verification
# --------------------------------------------------------------------------


@dataclass
class Match:
    a: Hashable
    b: Hashable
    kinds: List[str]
    transform: str = "none"
    contains: Optional[Hashable] = None  # for a crop: the image holding the other
    original: Optional[Hashable] = None  # the largest; None when equal in size
    median: float = 0.0
    excess: float = 0.0
    scores: Dict[str, float] = field(default_factory=dict)


def _norm(x: np.ndarray) -> Optional[np.ndarray]:
    s = float(x.std())
    if s < MIN_STD:
        return None
    return (x - float(x.mean())) / s


def _rank(x: np.ndarray) -> np.ndarray:
    """Each pixel's rank in [0, 1): unchanged by any monotonic tone change."""
    r = np.empty(x.size, np.float32)
    r[np.argsort(x.ravel(), kind="stable")] = np.arange(x.size, dtype=np.float32)
    return (r / x.size).reshape(x.shape)


def compare(x: np.ndarray, y: np.ndarray) -> Tuple[float, float]:
    """(median, excess) of block differences between two equal-shape grey arrays.

    Both are rank-normalized, so brightness, contrast and gamma changes cancel.
    Pixels clipped to black or white in either image are left out.  The frame
    is cut into GRID x GRID blocks; ``median`` is the typical block's mean
    |difference| and ``excess`` how far the worst block stands above it.  A
    re-encode spreads small differences everywhere; a moved subject puts a
    large one in a few blocks.
    """
    if _norm(x) is None or _norm(y) is None:
        return 9.9, 9.9
    rx, ry = _rank(x), _rank(y)
    ok = (x > CLIP_LO) & (x < CLIP_HI) & (y > CLIP_LO) & (y < CLIP_HI)
    diff = np.abs(rx - ry)
    h, w = diff.shape
    vals = []
    for by in range(GRID):
        for bx in range(GRID):
            ys = slice(by * h // GRID, (by + 1) * h // GRID)
            xs = slice(bx * w // GRID, (bx + 1) * w // GRID)
            m = ok[ys, xs]
            if m.sum() >= m.size // 2:
                vals.append(float(diff[ys, xs][m].mean()))
    if len(vals) < GRID * GRID // 4:
        return 9.9, 9.9  # mostly clipped: too little left to judge
    v = np.array(vals)
    med = float(np.median(v))
    return med, float(v.max() - med)


def _cmp_size(h: int, w: int) -> Tuple[int, int]:
    s = CMP / max(h, w)
    return max(int(round(w * s)), 8), max(int(round(h * s)), 8)


def _passes(median: float, excess: float) -> bool:
    return median <= MEDIAN_MAX and excess <= EXCESS_MAX


def _colour_changed(x: np.ndarray, y: np.ndarray) -> Dict[str, float]:
    """Mean/contrast differences of two aligned RGB arrays (0-255 scale)."""
    gx, gy = _grey(x), _grey(y)
    luma = float(gy.mean() - gx.mean())
    contrast = float(gy.std() / max(gx.std(), 1e-6))
    cx = x.astype(np.float32).mean(axis=(0, 1)) - gx.mean()
    cy = y.astype(np.float32).mean(axis=(0, 1)) - gy.mean()
    chroma = float(np.abs(cy - cx).max())
    # saturation: spread of channels around grey
    sx = float(np.abs(x.astype(np.float32) - gx[..., None]).mean())
    sy = float(np.abs(y.astype(np.float32) - gy[..., None]).mean())
    sat = sy / max(sx, 1e-6)
    return {"luma": luma, "contrast": contrast, "chroma": chroma, "saturation": sat}


def _is_colour_edit(c: Dict[str, float]) -> bool:
    return (
        abs(c["luma"]) > 8
        or not 0.9 <= c["contrast"] <= 1.1
        or c["chroma"] > 6
        or not 0.85 <= c["saturation"] <= 1.15
    )


def _resize_rgb(a: np.ndarray, w: int, h: int) -> np.ndarray:
    im = Image.fromarray(a)
    return np.asarray(im.resize((w, h), Image.Resampling.BILINEAR))


def _original(
    fa: Fingerprint, fb: Fingerprint, a: Hashable, b: Hashable
) -> Optional[Hashable]:
    pa, pb = fa.width * fa.height, fb.width * fb.height
    if pa > pb * 1.02:
        return a
    if pb > pa * 1.02:
        return b
    return None


def verify(
    cand: Candidate,
    img_a: np.ndarray,
    img_b: np.ndarray,
    fa: Fingerprint,
    fb: Fingerprint,
) -> Optional[Match]:
    """Check a candidate on pixels; return a labelled Match or None.

    img_a/img_b are working images (working_image) of cand.a and cand.b.
    """
    if cand.mode == "full":
        return _verify_full(cand, img_a, img_b, fa, fb)
    return _verify_window(cand, img_a, img_b, fa, fb)


def _verify_full(
    cand: Candidate,
    img_a: np.ndarray,
    img_b: np.ndarray,
    fa: Fingerprint,
    fb: Fingerprint,
) -> Optional[Match]:
    a2 = np.ascontiguousarray(apply_t(img_a, cand.t))
    ha, wa = a2.shape[:2]
    hb, wb = img_b.shape[:2]
    if abs(wa / ha - wb / hb) > 0.03 * (wb / hb):
        return None  # other aspect ratio: a crop, if anything
    w, h = _cmp_size(hb, wb)
    xa, xb = _resize_rgb(a2, w, h), _resize_rgb(img_b, w, h)
    med, excess = compare(_grey(xa), _grey(xb))
    if not _passes(med, excess):
        return None
    kinds = []
    if cand.t:
        kinds.append("rotate_flip")
    # dimensions after undoing the transform
    a_w, a_h = (fa.height, fa.width) if cand.t % 2 else (fa.width, fa.height)
    if abs(a_w - fb.width) > 0.02 * fb.width or abs(a_h - fb.height) > 0.02 * fb.height:
        kinds.append("rescale")
    c = _colour_changed(xa, xb)
    if _is_colour_edit(c):
        kinds.append("colour_exposure")
    if not kinds:
        kinds.append("reencode")  # same frame and size, other bytes
    return Match(
        cand.a,
        cand.b,
        kinds,
        transform=TRANSFORM_NAMES[cand.t],
        original=_original(fa, fb, cand.a, cand.b),
        median=med,
        excess=excess,
        scores=c,
    )


def match_template(image: np.ndarray, tmpl: np.ndarray) -> Tuple[float, int, int]:
    """Best normalized cross-correlation of ``tmpl`` over every position of ``image``.

    Returns (ncc, x, y) of the top-left corner.  FFT correlation plus
    integral-image local statistics, so all positions cost one FFT pair.
    """
    H, W = image.shape
    h, w = tmpl.shape
    if h > H or w > W:
        return -1.0, 0, 0
    t = tmpl - tmpl.mean()
    tn = float(np.sqrt((t * t).sum()))
    if tn < 1e-6:
        return -1.0, 0, 0
    fh, fw = H + h, W + w
    corr = np.fft.irfft2(
        np.fft.rfft2(image, (fh, fw)) * np.conj(np.fft.rfft2(t, (fh, fw))), (fh, fw)
    )[: H - h + 1, : W - w + 1]
    ii = np.pad(image, ((1, 0), (1, 0))).cumsum(0).cumsum(1)
    i2 = np.pad(image * image, ((1, 0), (1, 0))).cumsum(0).cumsum(1)

    def box(a: np.ndarray) -> np.ndarray:
        return a[h:, w:] - a[:-h, w:] - a[h:, :-w] + a[:-h, :-w]

    n = h * w
    s1, s2 = box(ii), box(i2)
    var = np.maximum(s2 - s1 * s1 / n, 1e-6)
    ncc_map = corr / (np.sqrt(var) * tn)
    y, x = np.unravel_index(int(np.argmax(ncc_map)), ncc_map.shape)
    return float(ncc_map[y, x]), int(x), int(y)


CROP_SCALES = tuple(float(x) for x in np.linspace(0.40, 0.97, 30))


def _verify_window(
    cand: Candidate,
    img_a: np.ndarray,
    img_b: np.ndarray,
    fa: Fingerprint,
    fb: Fingerprint,
) -> Optional[Match]:
    """Is b a crop of a?  Search every scale and position, not just the window.

    The window that matched only says "worth a look".  The crop keeps its own
    aspect ratio, so only its scale in a is unknown: a's grey image is
    resized for each scale and the crop is matched at every position.
    """
    ha, wa = img_a.shape[:2]
    hb, wb = img_b.shape[:2]
    ga = _grey(img_a)
    sw_, sh_ = _cmp_size(hb, wb)
    s = SEARCH / max(hb, wb)
    tw, th = max(int(round(wb * s)), 8), max(int(round(hb * s)), 8)
    tmpl = _resize(_grey(img_b), tw, th)
    best_ncc, best_frac = -1.0, 1.0
    for frac in CROP_SCALES:  # crop width as a fraction of a's width
        scale = tw / (frac * wa)  # a's pixels -> search pixels
        aw, ah = int(round(wa * scale)), int(round(ha * scale))
        if ah < th or aw < tw:
            continue
        r, x, y = match_template(_resize(ga, aw, ah), tmpl)
        if r > best_ncc:
            best_ncc, best_frac = r, frac
    if best_ncc < NCC_MIN:
        return None
    # fine pass at comparison resolution, around the best scale
    fine = _resize(_grey(img_b), sw_, sh_)
    best_ncc, box = -1.0, None
    for frac in best_frac * (1 + np.linspace(-0.04, 0.04, 17)):
        scale = sw_ / (frac * wa)
        aw, ah = int(round(wa * scale)), int(round(ha * scale))
        if ah < sh_ or aw < sw_:
            continue
        r, x, y = match_template(_resize(ga, aw, ah), fine)
        if r > best_ncc:
            best_ncc, box = r, (x / scale, y / scale, sw_ / scale, sh_ / scale)
    if box is None or best_ncc < NCC_MIN:
        return None
    x0, y0, rw, rh = box
    if rw >= wa * 0.97 and rh >= ha * 0.97:
        return None  # the whole frame: the full-frame path decides that
    region_rgb = img_a[
        int(round(y0)) : int(round(y0 + rh)), int(round(x0)) : int(round(x0 + rw))
    ]
    xa, xb = _resize_rgb(region_rgb, sw_, sh_), _resize_rgb(img_b, sw_, sh_)
    med, excess = compare(_grey(xa), _grey(xb))
    if not _passes(med, excess):
        return None
    c = _colour_changed(xa, xb)
    kinds = ["crop"]
    if _is_colour_edit(c):
        kinds.append("colour_exposure")
    return Match(
        cand.a,
        cand.b,
        kinds,
        contains=cand.a,
        original=cand.a,
        median=med,
        excess=excess,
        scores={**c, "x": x0 / wa, "y": y0 / ha, "w": rw / wa, "h": rh / ha},
    )


def find_matches(
    images: Dict[Hashable, Tuple[np.ndarray, int, int]],
) -> List[Match]:
    """All verified matches among in-memory working images {key: (rgb, width, height)}."""
    fps = {k: fingerprint(rgb, w, h) for k, (rgb, w, h) in images.items()}
    out = []
    for c in candidates(fps):
        m = verify(c, images[c.a][0], images[c.b][0], fps[c.a], fps[c.b])
        if m is not None:
            out.append(m)
    return out


def groups(matches: Sequence[Match]) -> List[List[Hashable]]:
    """Connected groups of matched keys."""
    parent: Dict[Hashable, Hashable] = {}

    def find(x: Hashable) -> Hashable:
        parent.setdefault(x, x)
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for m in matches:
        ra, rb = find(m.a), find(m.b)
        if ra != rb:
            parent[rb] = ra
    out: Dict[Hashable, List[Hashable]] = {}
    for x in list(parent):
        out.setdefault(find(x), []).append(x)
    return [sorted(g, key=str) for g in out.values() if len(g) > 1]
