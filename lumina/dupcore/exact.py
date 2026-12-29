"""Exact duplicates: size first, then partial SHA-256, then full SHA-256.

Standard library only.  The caller supplies the files as (key, path, size)
and gets back groups of keys whose contents are byte-identical.  A file is
read only when another file shares its size, and read in full only when
another file also shares its first and last ``PARTIAL_CHUNK`` bytes.
"""

from __future__ import annotations

import hashlib
from collections import defaultdict
from typing import Callable, Dict, Hashable, Iterable, List, Optional, Tuple, TypeVar

PARTIAL_CHUNK = 64 * 1024
FULL_CHUNK = 1024 * 1024

FileRef = Tuple[Hashable, str, int]  # (key, path, size)
K = TypeVar("K", bound=Hashable)
V = TypeVar("V", bound=Hashable)


def partial_digest(path: str, size: int, chunk: int = PARTIAL_CHUNK) -> str:
    """SHA-256 of the first and last ``chunk`` bytes; of the whole file when small."""
    h = hashlib.sha256()
    with open(path, "rb") as f:
        if size <= 2 * chunk:
            h.update(f.read())
        else:
            h.update(f.read(chunk))
            f.seek(size - chunk)
            h.update(f.read(chunk))
    return h.hexdigest()


def full_digest(
    path: str, tick: Optional[Callable[[], None]] = None, chunk: int = FULL_CHUNK
) -> str:
    """SHA-256 of the whole file; ``tick`` is called every 64 chunks."""
    h = hashlib.sha256()
    n = 0
    with open(path, "rb") as f:
        while True:
            b = f.read(chunk)
            if not b:
                break
            h.update(b)
            n += 1
            if tick and n % 64 == 0:
                tick()
    return h.hexdigest()


def group_by(items: Iterable[Tuple[K, V]]) -> Dict[V, List[K]]:
    """{value: [keys]} for (key, value) items, keeping only values shared by 2+ keys."""
    out: Dict[V, List[K]] = defaultdict(list)
    for key, value in items:
        out[value].append(key)
    return {v: ks for v, ks in out.items() if len(ks) > 1}


def exact_groups(
    files: Iterable[FileRef],
    on_error: Optional[Callable[[Hashable, OSError], None]] = None,
    min_size: int = 1,
) -> List[Tuple[str, int, List[Hashable]]]:
    """Return [(sha256, size, [keys])] for byte-identical files, largest waste first."""
    refs = [f for f in files if f[2] >= min_size]
    path_of = {k: p for k, p, _ in refs}

    same_size = group_by((k, s) for k, _, s in refs)
    partial: List[Tuple[Hashable, Tuple[int, str]]] = []
    for size, keys in same_size.items():
        for k in keys:
            try:
                partial.append((k, (size, partial_digest(path_of[k], size))))
            except OSError as e:
                if on_error:
                    on_error(k, e)

    full: List[Tuple[Hashable, Tuple[int, str]]] = []
    for (size, pd), keys in group_by(partial).items():
        for k in keys:
            if size <= 2 * PARTIAL_CHUNK:
                full.append((k, (size, pd)))  # partial digest covered the file
                continue
            try:
                full.append((k, (size, full_digest(path_of[k]))))
            except OSError as e:
                if on_error:
                    on_error(k, e)

    groups = [
        (d, size, sorted(ks, key=str)) for (size, d), ks in group_by(full).items()
    ]
    groups.sort(key=lambda g: (-(len(g[2]) - 1) * g[1], g[0]))
    return groups
