# Changed copies: the variant duplicate layer

Lumina finds exact duplicates by checksum (layer `exact`) and near
duplicates by hash (layers `reimport` to `near_duplicate`).  The `variant`
layer finds the same image **changed**:

| Kind | Example |
|---|---|
| `rescale` | resolution changed (an export, a web copy) |
| `reencode` | other format or quality, same pixel size |
| `rotate_flip` | rotated 90/180/270 degrees or mirrored |
| `colour_exposure` | brightness, gamma, saturation or contrast edited |
| `crop` | a part of a larger image |

A pair can carry more than one kind (a crop that was also rescaled).
Each pair records which copy is the original: the larger one by area
(more than 2 % larger), or the container of a crop.  When both copies are
the same size, `original` is empty: the pixels do not say which came first.

Nothing is deleted, archived or merged by this layer.  Every pair waits in
`duplicate_candidates` for the owner's decision through the existing review
API (`/api/catalogs/{id}/duplicates/...`).

## Parts

| Part | Path | Depends on |
|---|---|---|
| Exact core | `lumina/dupcore/exact.py` | standard library |
| Visual core | `lumina/dupcore/visual.py` | Pillow, NumPy >= 2.0 |
| Layer | `lumina/analysis/dedup/layers/l6_variant.py` | dupcore, database |
| Job | `lumina/jobs/definitions/detect_variants.py` (`detect_variants`) | layer |
| Migration | `lumina/db/migrations/variant_layer.py` | |
| Reporter | `scripts/lumina_job_reporter.py` | standard library |

`lumina/dupcore` imports nothing from lumina and holds no data, so another
tool can vendor or import it.

### `lumina.dupcore.exact`

```python
exact_groups(files, on_error=None, min_size=1) -> [(sha256, size, [keys])]
```

`files` is an iterable of `(key, path, size)`.  A file is read only when
another file has its size; read in full only when another file also shares
its first and last 64 KiB.  Groups come largest wasted space first.
Helpers: `partial_digest(path, size)`, `full_digest(path)`, `group_by(items)`.

### `lumina.dupcore.visual`

```python
working_image(pil_image) -> rgb array, long side 256 (caller applies EXIF orientation)
fingerprint(rgb, width, height) -> Fingerprint     # to_json() / from_json()
candidates({key: Fingerprint}) -> iterator of Candidate
verify(candidate, rgb_a, rgb_b, fp_a, fp_b) -> Match | None
find_matches({key: (rgb, width, height)}) -> [Match]
groups([Match]) -> [[key, ...]]
```

`Match` carries `a`, `b`, `kinds`, `transform`, `contains` (the key of the
image that contains a crop), `original`, `median`, `excess` and `scores`.

## Method per kind

Two stages.  A cheap stage proposes candidate pairs; a pixel check decides.
No hash decides a match on its own.

| Kind | Candidate | Verification | Why |
|---|---|---|---|
| exact | size, then partial and full SHA-256 | none needed | bytes equal |
| rescale, reencode | 64-bit pHash, Hamming <= 14 | pixel check at 160 px | pHash is stable under resize and compression |
| rotate_flip | pHash of each of the 8 rotations/flips | pixel check after undoing the transform | the transform is found, not guessed |
| colour_exposure | pHash (it ignores mean brightness and uniform contrast) | rank-normalized pixel check | ranks are unchanged by any monotonic tone curve |
| crop | the crop's whole-frame hash against 256 window hashes of the other image | template match over 30 scales and every position, then the pixel check | the window grid only says "worth a look"; the search finds the box |

The kind labels come from the verified alignment: `rotate_flip` if a
transform was needed, `rescale` if the sizes differ by more than 2 %,
`colour_exposure` if mean, contrast or colour moved past a threshold,
else `reencode`.

## Avoiding false matches

The brief for this work reports that capture time, colour histograms and
CLIP embeddings matched different photos in earlier runs.  None of them is
used.

- **Pixels decide.**  After alignment both images are cut into 16 x 16
  blocks at 160 px.  `median` is the typical block's mean rank difference;
  `excess` is how far the worst block stands above it.  A re-encode spreads
  small differences everywhere.  A moved subject or another burst frame
  puts a large difference in a few blocks.  A pair passes only with
  `median <= 0.10` and `excess <= 0.16`.
- **Tone edits cancel, content changes do not.**  Ranks absorb brightness,
  gamma and contrast curves.  Pixels clipped to black or white in either
  copy are left out.
- **Flat images never match.**  Images with grey standard deviation under 6
  levels carry too little structure and are skipped.
- **Same checksum** is left to the exact layer.
- **Reviewed pairs** in `suppression_pairs` are never proposed again.

## Precision and recall (synthetic set)

`tests/dupcore/test_visual_precision.py` builds its own images
(`tests/dupcore/synth.py`): 24 drawn scenes, one changed copy of each per
kind, plus hard negatives: a burst-like frame with the subject moved, a
panned view of the same scene, and flat images.  No photographs.

The test fails on any false match and on recall below the floors
(0.95 for rescale, reencode and rotate_flip; 0.8 for colour and crop).

Result of the last run (196 images, 299 verified matches):

| Kind | Expected pairs | Found | Recall | Precision |
|---|---|---|---|---|
| rescale | 24 | 24 | 1.00 | 1.00 |
| reencode | 24 | 24 | 1.00 | 1.00 |
| rotate_flip | 24 | 24 | 1.00 | 1.00 |
| colour_exposure | 24 | 20 | 0.83 | 1.00 |
| crop | 24 | 21 | 0.88 | 1.00 |

No pair touched a negative image.  The four colour misses are contrast
edits; see "Known limits".

## Cost

Measured on the synthetic set, one core of the machine named below.
Estimates for 10,000 images are marked as estimates: they scale the
measured per-item times and are not measured.

Machine: AMD Ryzen 9 5950X, one Python 3.11 process, NumPy 2.4, in the
lumina container image.  Synthetic images are decoded in memory, so file
decode time is not included.

| Stage | Measured (196 images) | Per item | 10,000 images (ESTIMATE) |
|---|---|---|---|
| fingerprint | 6.23 s | 32 ms per image | about 320 s, plus file decode (not measured) |
| candidates | 0.03 s | O(n^2) | about 80 s (0.03 s x (10,000/196)^2) |
| verify, full frame | 1.74 s for 355 candidates | 4.9 ms per candidate | 5 s per 1,000 candidates |
| verify, crop | 41.69 s for 510 candidates | 82 ms per candidate | 82 s per 1,000 candidates |

How many candidates a real catalog yields is not known until it is
measured: the synthetic set is dense with related images by design.
Crop verification is the dominant cost per candidate, so the crop
candidate count decides the run time.

Stages are resumable:

- fingerprints are stored per image in `image_fingerprints` and reused
  while the image's checksum is unchanged; a stop keeps every committed one;
- verified pairs are stored as they are found; a rerun skips them;
- rejected pairs are not stored, so a rerun checks them again.

## Running it and reporting progress

`detect_variants` is an ordinary lumina job:
`POST /api/jobs/submit {"catalog_id": ..., "job_type": "detect_variants"}`.
It writes progress (`phase`, `current`, `total`) at most every 5 s.

`scripts/lumina_job_reporter.py run --catalog <id>` starts the job, or
attaches to a running one, follows it, and posts its state to a scheduler's
work endpoint (`POST $MEMENTO_URL/api/work`).  The bearer key is read from
`MEMENTO_DAEMON_API_KEY` or the file named by `MEMENTO_DAEMON_API_KEY_FILE`
and never printed.  Details carry counts only; paths are stripped.

| Exit | Meaning | Posted state |
|---|---|---|
| 0 | job succeeded | `done`, counts |
| 1 | job failed or was cancelled | `failed` / `stopped` |
| 2 | no progress for `--stall-min` (default 30) | `failed`, "no lumina progress for N min" |
| 3 | lumina API unreachable | `failed`, "lumina API unreachable" |

The reporter runs on the host next to the lumina container and talks to
lumina's published port, so the container needs no route to the scheduler.

## Known limits

- Strong contrast edits (x1.4 on the synthetic set) can fail the pixel
  check: colour recall is below 1.0 (see the table).
- A crop that was also rotated is not searched.
- Bursts where almost nothing moved can look like one image; the synthetic
  negatives move the subject by a fifth of the frame.
- Rejected candidates are checked again on every run.
- The candidate stage compares every image with every other (O(n^2)); it is
  vectorized, but very large catalogs will want blocking (for example by
  folder or by date) before it.
