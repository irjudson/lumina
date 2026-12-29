"""L6: the same image changed — rescaled, re-encoded, rotated or flipped,
colour or exposure edited, or cropped (lumina.dupcore.visual).

Three resumable stages over one catalog:

1. fingerprint  every active still image without a fingerprint for its
                current checksum (stored in image_fingerprints)
2. candidates   cheap Hamming search over all fingerprints
3. verify       pixel check of each candidate not yet in duplicate_candidates;
                verified pairs are written as layer 'variant' for review

Pairs with the same checksum are left to L1 (exact).  Nothing is decided
here: every pair waits for the owner's choice in the review API.
"""

from __future__ import annotations

import json
import logging
from collections import OrderedDict
from pathlib import Path
from typing import Any, Callable, Dict, Optional, Set, Tuple

import numpy as np
from PIL import Image, ImageOps
from sqlalchemy import text

from lumina.dupcore import visual

from ..pipeline import load_suppression_set, upsert_candidate
from ..types import CandidatePair

logger = logging.getLogger(__name__)

LAYER = "variant"
BATCH = 200

UPSERT_FINGERPRINT = """
INSERT INTO image_fingerprints
    (image_id, catalog_id, checksum, fingerprint, error, computed_at)
VALUES (:id, CAST(:cid AS uuid), :ck, CAST(:fp AS jsonb), :err, NOW())
ON CONFLICT (image_id) DO UPDATE SET
    checksum = EXCLUDED.checksum,
    fingerprint = EXCLUDED.fingerprint,
    error = EXCLUDED.error,
    computed_at = EXCLUDED.computed_at
"""

LOAD_FINGERPRINTS = """
SELECT i.id, i.source_path, i.checksum, f.fingerprint
FROM images i JOIN image_fingerprints f ON f.image_id = i.id
WHERE i.catalog_id = CAST(:cid AS uuid) AND i.status_id = 'active'
  AND f.fingerprint IS NOT NULL
  AND f.checksum IS NOT DISTINCT FROM i.checksum
"""

Report = Callable[[str, int, Optional[int]], None]


def load_working(path: str) -> np.ndarray:
    """Working image (long side visual.WORK) of a file, EXIF orientation applied."""
    p = Path(path)
    from lumina.shared.thumbnail_utils import RAW_EXTENSIONS, load_raw_image

    if p.suffix.lower() in RAW_EXTENSIONS:
        img, err = load_raw_image(p)
        if img is None:
            raise OSError(err or "RAW decode failed")
    else:
        try:
            from pillow_heif import register_heif_opener

            register_heif_opener()
        except ImportError:  # pragma: no cover - optional
            pass
        img = Image.open(p)
        img.draft("RGB", (visual.WORK * 2, visual.WORK * 2))  # fast JPEG decode
        img = ImageOps.exif_transpose(img)
    return visual.working_image(img)


def _fingerprint_stage(
    catalog_id: str,
    session: Any,
    load: Callable[[str], np.ndarray],
    report: Report,
    should_stop: Callable[[], bool],
) -> Tuple[int, int, bool]:
    """Fingerprint images that need it.  Returns (done, errors, stopped)."""
    where = """
        FROM images i
        LEFT JOIN image_fingerprints f ON f.image_id = i.id
        WHERE i.catalog_id = CAST(:cid AS uuid) AND i.status_id = 'active'
          AND coalesce(i.file_type, 'image') != 'video'
          AND (f.image_id IS NULL OR f.checksum IS DISTINCT FROM i.checksum)
    """
    total = session.execute(
        text(f"SELECT count(*) {where}"), {"cid": catalog_id}
    ).scalar()
    done = errors = 0
    report("fingerprint", 0, total)
    while True:
        rows = session.execute(
            text(
                f"SELECT i.id, i.source_path, i.checksum, i.width, i.height {where}"
                " ORDER BY i.id LIMIT :n"
            ),
            {"cid": catalog_id, "n": BATCH},
        ).fetchall()
        if not rows:
            return done, errors, False
        for image_id, path, checksum, width, height in rows:
            fp_json: Optional[str] = None
            err: Optional[str] = None
            try:
                rgb = load(path)
                h, w = rgb.shape[:2]
                W, H = int(width or w), int(height or h)
                if W != H and (W > H) != (w > h):  # stored size is pre-EXIF-rotation
                    W, H = H, W
                fp = visual.fingerprint(rgb, W, H)
                fp_json = json.dumps(fp.to_json())
            except Exception as e:  # noqa: BLE001 - one bad file must not stop the run
                errors += 1
                err = f"{type(e).__name__}: {e}"[:300]
            session.execute(
                text(UPSERT_FINGERPRINT),
                {
                    "id": image_id,
                    "cid": catalog_id,
                    "ck": checksum,
                    "fp": fp_json,
                    "err": err,
                },
            )
            done += 1
            report("fingerprint", done, total)
            if should_stop():
                session.commit()
                return done, errors, True
        session.commit()


def run_variant_layer(
    catalog_id: str,
    session: Any,
    report: Report = lambda phase, current, total: None,
    should_stop: Callable[[], bool] = lambda: False,
    load: Callable[[str], np.ndarray] = load_working,
    cache_size: int = 256,
) -> Dict[str, Any]:
    """Run all three stages; returns counts only."""
    done, errors, stopped = _fingerprint_stage(
        catalog_id, session, load, report, should_stop
    )
    if stopped:
        return {
            "outcome": "stopped",
            "fingerprinted": done,
            "fingerprint_errors": errors,
        }

    rows = session.execute(
        text(LOAD_FINGERPRINTS),
        {"cid": catalog_id},
    ).fetchall()
    path_of = {r[0]: r[1] for r in rows}
    checksum_of = {r[0]: r[2] for r in rows}
    fps = {r[0]: visual.Fingerprint.from_json(r[3]) for r in rows}

    report("candidates", 0, None)
    cands = [
        c
        for c in visual.candidates(fps)
        if not (checksum_of[c.a] and checksum_of[c.a] == checksum_of[c.b])
    ]

    existing: Set[Tuple[str, str]] = {
        (r[0], r[1])
        for r in session.execute(
            text(
                "SELECT image_id_a, image_id_b FROM duplicate_candidates"
                " WHERE catalog_id = CAST(:cid AS uuid) AND layer = :layer"
            ),
            {"cid": catalog_id, "layer": LAYER},
        ).fetchall()
    }
    suppressed = load_suppression_set(catalog_id, session)

    def pair(c: visual.Candidate) -> Tuple[str, str]:
        a, b = str(c.a), str(c.b)
        return (a, b) if a < b else (b, a)

    todo = [c for c in cands if pair(c) not in existing and pair(c) not in suppressed]

    cache: "OrderedDict[str, np.ndarray]" = OrderedDict()

    def pixels(key: str) -> np.ndarray:
        if key in cache:
            cache.move_to_end(key)
            return cache[key]
        arr = load(path_of[key])
        cache[key] = arr
        if len(cache) > cache_size:
            cache.popitem(last=False)
        return arr

    verified = rejected = verify_errors = 0
    kinds: Dict[str, int] = {k: 0 for k in visual.KINDS}
    report("verify", 0, len(todo))
    for n, c in enumerate(todo, start=1):
        try:
            m = visual.verify(c, pixels(str(c.a)), pixels(str(c.b)), fps[c.a], fps[c.b])
        except Exception as e:  # noqa: BLE001
            verify_errors += 1
            logger.warning(f"variant verify failed: {type(e).__name__}")
            m = None
        if m is None:
            rejected += 1
        else:
            verified += 1
            for k in m.kinds:
                kinds[k] += 1
            upsert_candidate(
                CandidatePair(
                    image_id_a=str(m.a),
                    image_id_b=str(m.b),
                    layer=LAYER,
                    confidence=round(max(0.0, 1.0 - m.median - m.excess), 4),
                    detection_meta={
                        "kinds": m.kinds,
                        "transform": m.transform,
                        "contains": m.contains,
                        "original": m.original,
                        "median": round(m.median, 4),
                        "excess": round(m.excess, 4),
                        "scores": {k: round(float(v), 4) for k, v in m.scores.items()},
                    },
                ),
                session,
            )
        if n % BATCH == 0:
            session.commit()
        report("verify", n, len(todo))
        if should_stop():
            session.commit()
            return {"outcome": "stopped", "verified": verified, "rejected": rejected}
    session.commit()
    return {
        "outcome": "done",
        "fingerprinted": done,
        "fingerprint_errors": errors,
        "images": len(fps),
        "candidates": len(cands),
        "checked": len(todo),
        "verified": verified,
        "rejected": rejected,
        "verify_errors": verify_errors,
        "by_kind": kinds,
    }
