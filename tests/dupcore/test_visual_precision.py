"""Precision and recall per kind on a synthetic set (no photographs).

Positives: each base and its changed copy.  Negatives: other bases, a
burst-like frame (one object moved), a panned view of the same scene, and
flat images.  Precision must be 1.0 for every kind: a false match would put
two different photos in front of the owner as one.
"""

import time

import pytest

from lumina.dupcore.visual import KINDS, candidates, fingerprint, verify, working_image

from .synth import build


@pytest.fixture(scope="module")
def evaluated():
    items = build()
    images = {
        it.key: (working_image(it.img), it.img.width, it.img.height) for it in items
    }
    t = {
        "fingerprint": 0.0,
        "candidates": 0.0,
        "verify_full": 0.0,
        "verify_window": 0.0,
    }
    n = {"full": 0, "window": 0}
    t0 = time.perf_counter()
    fps = {k: fingerprint(rgb, w, h) for k, (rgb, w, h) in images.items()}
    t["fingerprint"] = time.perf_counter() - t0
    t0 = time.perf_counter()
    cands = list(candidates(fps))
    t["candidates"] = time.perf_counter() - t0
    matches = []
    for c in cands:
        t0 = time.perf_counter()
        m = verify(c, images[c.a][0], images[c.b][0], fps[c.a], fps[c.b])
        t["verify_" + c.mode] += time.perf_counter() - t0
        n[c.mode] += 1
        if m is not None:
            matches.append(m)
    return items, matches, (t, n)


def _related(a, b, by_key):
    ia, ib = by_key[a], by_key[b]
    if ia.base is None or ib.base is None or ia.base != ib.base:
        return False
    return True


def _expected_kind(a, b, by_key):
    """The kind a (base, copy) pair must carry; None for pairs between copies."""
    ia, ib = by_key[a], by_key[b]
    if ia.kind == "base" and ib.kind != "base":
        return ib.kind
    if ib.kind == "base" and ia.kind != "base":
        return ia.kind
    return None


def per_kind(items, matches):
    by_key = {it.key: it for it in items}
    expected = {
        k: {(f"b{it.base}", it.key) for it in items if it.kind == k} for k in KINDS
    }
    found = {k: set() for k in KINDS}
    labelled = {k: 0 for k in KINDS}
    false_by_kind = {k: [] for k in KINDS}
    for m in matches:
        pair = tuple(sorted((m.a, m.b)))
        for k in m.kinds:
            labelled[k] += 1
            if not _related(m.a, m.b, by_key):
                false_by_kind[k].append(pair)
        ek = _expected_kind(m.a, m.b, by_key)
        if ek and ek in m.kinds:
            base = m.a if by_key[m.a].kind == "base" else m.b
            other = m.b if base == m.a else m.a
            found[ek].add((base, other))
    table = {}
    for k in KINDS:
        n = len(expected[k])
        prec = 1.0 - len(false_by_kind[k]) / labelled[k] if labelled[k] else 1.0
        table[k] = {
            "expected": n,
            "found": len(found[k] & expected[k]),
            "recall": len(found[k] & expected[k]) / n if n else 1.0,
            "labelled": labelled[k],
            "false": false_by_kind[k],
            "precision": prec,
        }
    return table


def test_report_and_precision(evaluated, capsys):
    items, matches, (t, n) = evaluated
    table = per_kind(items, matches)
    with capsys.disabled():
        print(f"\n{len(items)} images, {len(matches)} verified matches")
        print(
            "seconds: "
            + ", ".join(f"{k} {v:.2f}" for k, v in t.items())
            + f"; candidates: full {n['full']}, window {n['window']}"
        )
        print(
            f"{'kind':16} {'expected':>8} {'found':>6} {'recall':>7} {'precision':>9}"
        )
        for k, r in table.items():
            print(
                f"{k:16} {r['expected']:8d} {r['found']:6d} {r['recall']:7.2f}"
                f" {r['precision']:9.2f}"
            )
    for k, r in table.items():
        assert r["false"] == [], f"{k}: false matches {r['false']}"


@pytest.mark.parametrize(
    "kind,floor",
    [
        ("rescale", 0.95),
        ("reencode", 0.95),
        ("rotate_flip", 0.95),
        ("colour_exposure", 0.8),
        ("crop", 0.8),
    ],
)
def test_recall_floor(evaluated, kind, floor):
    items, matches, _ = evaluated
    assert per_kind(items, matches)[kind]["recall"] >= floor


def test_no_match_touches_a_negative(evaluated):
    items, matches, _ = evaluated
    neg = {it.key for it in items if it.kind == "negative"}
    bad = [(m.a, m.b, m.kinds) for m in matches if m.a in neg or m.b in neg]
    assert bad == []


def test_crop_names_container_and_original(evaluated):
    items, matches, _ = evaluated
    crops = [m for m in matches if "crop" in m.kinds]
    assert crops
    for m in crops:
        assert m.contains == m.a and m.original == m.a
        assert not m.b.startswith("b") or m.b.endswith("-crop")


def test_rescale_names_the_larger_as_original(evaluated):
    items, matches, _ = evaluated
    for m in matches:
        if m.kinds == ["rescale"] and {m.a, m.b} & {
            it.key for it in items if it.kind == "base"
        }:
            base = m.a if "-" not in m.a else m.b
            assert m.original == base
