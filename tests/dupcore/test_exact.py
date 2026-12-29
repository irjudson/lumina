"""lumina.dupcore.exact: size, partial and full SHA-256 grouping."""

import hashlib
import os

from lumina.dupcore.exact import (
    PARTIAL_CHUNK,
    exact_groups,
    full_digest,
    partial_digest,
)


def _w(p, data):
    p.write_bytes(data)
    return (p.name, str(p), len(data))


def test_groups_identical_files_only(tmp_path):
    big = os.urandom(3 * PARTIAL_CHUNK)
    mid = bytearray(big)
    mid[len(mid) // 2] ^= 1  # same size and ends, other middle
    refs = [
        _w(tmp_path / "a", big),
        _w(tmp_path / "b", big),
        _w(tmp_path / "c", bytes(mid)),
        _w(tmp_path / "s1", b"small"),
        _w(tmp_path / "s2", b"small"),
        _w(tmp_path / "u", b"unique!"),
    ]
    groups = exact_groups(refs)
    assert [(g[1], g[2]) for g in groups] == [(len(big), ["a", "b"]), (5, ["s1", "s2"])]
    assert groups[0][0] == hashlib.sha256(big).hexdigest()


def test_unique_sizes_are_never_read(tmp_path, monkeypatch):
    import lumina.dupcore.exact as m

    refs = [_w(tmp_path / "a", b"1"), _w(tmp_path / "b", b"22")]
    monkeypatch.setattr(
        m, "partial_digest", lambda *a: (_ for _ in ()).throw(AssertionError)
    )
    assert exact_groups(refs) == []


def test_unreadable_file_goes_to_on_error(tmp_path):
    refs = [_w(tmp_path / "a", b"xx"), ("gone", str(tmp_path / "gone"), 2)]
    errors = []
    assert exact_groups(refs, on_error=lambda k, e: errors.append(k)) == []
    assert errors == ["gone"]


def test_partial_equals_full_for_small(tmp_path):
    p = tmp_path / "f"
    p.write_bytes(b"hello")
    assert (
        partial_digest(str(p), 5)
        == full_digest(str(p))
        == hashlib.sha256(b"hello").hexdigest()
    )
