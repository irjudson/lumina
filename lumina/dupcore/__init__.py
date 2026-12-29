"""Duplicate-finding core with no lumina imports.

``exact``   stdlib only: size grouping, partial and full SHA-256.
``visual``  Pillow + NumPy: perceptual fingerprints and pixel-level
            verification of the same image changed (rescaled, re-encoded,
            rotated or flipped, colour or exposure edited, cropped).

Nothing here reads a database, writes a file, or knows about lumina, so
another tool can copy or import it as is.
"""
