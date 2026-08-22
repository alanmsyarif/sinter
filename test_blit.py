"""Self-check for the two passes that used to eat the memory budget.

    blender -b --python test_blit.py

Dilation moved to the GPU and the normal encode is now chunked. Both are silent
failures if they go wrong: a slightly wrong atlas still looks like an atlas. So the
GPU flood is pinned against the numpy algorithm it replaced, and the chunking is
pinned against the whole-array result.
"""

import os
import sys

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from sinter import blit  # noqa: E402


def reference_dilate(rgba, size, iterations):
    """The np.roll version, kept only as the oracle for the GPU one."""
    image = rgba.reshape(size, size, 4).copy()
    neighbours = ((-1, 0), (1, 0), (0, -1), (0, 1), (-1, -1), (-1, 1), (1, -1), (1, 1))
    for _ in range(iterations):
        mask = image[..., 3] > 0.0
        if mask.all():
            break
        accumulated = np.zeros((size, size, 3), dtype=np.float32)
        count = np.zeros((size, size), dtype=np.float32)
        for dy, dx in neighbours:
            shifted_mask = np.roll(mask, (dy, dx), axis=(0, 1)).astype(np.float32)
            accumulated += np.roll(image[..., :3], (dy, dx), axis=(0, 1)) * shifted_mask[..., None]
            count += shifted_mask
        fill = (~mask) & (count > 0.0)
        image[fill, :3] = accumulated[fill] / count[fill][:, None]
        image[fill, 3] = 1.0
    return image.reshape(-1)


def patchy_atlas(size, coverage, seed=0):
    rng = np.random.default_rng(seed)
    rgba = np.zeros((size * size, 4), dtype=np.float32)
    covered = rng.random(size * size) < coverage
    rgba[covered, :3] = rng.random((int(covered.sum()), 3), dtype=np.float32)
    rgba[covered, 3] = 1.0
    return rgba.reshape(-1)


def test_dilate_matches_the_numpy_flood():
    size = 64
    atlas = patchy_atlas(size, 0.3)
    got = blit.dilate(atlas.copy(), size, 4)
    want = reference_dilate(atlas, size, 4)

    # RGBA16F carries ~3 decimal digits, and the source raster is 16F anyway.
    assert np.abs(got - want).max() < 2e-3, np.abs(got - want).max()
    grew = got.reshape(-1, 4)[:, 3] > 0.0
    assert (grew == (want.reshape(-1, 4)[:, 3] > 0.0)).all()
    assert grew.sum() > (atlas.reshape(-1, 4)[:, 3] > 0.0).sum(), "nothing spread"


def test_dilate_of_zero_is_the_input():
    atlas = patchy_atlas(32, 0.5)
    assert blit.dilate(atlas, 32, 0) is atlas


def test_dilate_leaves_a_full_atlas_alone():
    size = 32
    atlas = patchy_atlas(size, 1.0)
    assert np.abs(blit.dilate(atlas.copy(), size, 3) - atlas).max() < 2e-3


def test_tangent_encode_is_per_texel():
    """What chunking bake_normal_map assumes: no texel reads its neighbour."""
    rng = np.random.default_rng(1)
    count = 4096
    high = (rng.random((count, 3), dtype=np.float32) * 2.0 - 1.0)
    tangent = (rng.random((count, 3), dtype=np.float32) * 2.0 - 1.0)
    low = (rng.random((count, 3), dtype=np.float32) * 2.0 - 1.0)
    sign = np.where(rng.random(count) < 0.5, -1.0, 1.0).astype(np.float32)

    whole = blit.to_tangent_space(high, tangent, sign, low)
    chunked = np.concatenate([
        blit.to_tangent_space(high[cut], tangent[cut], sign[cut], low[cut])
        for cut in (slice(0, 1000), slice(1000, 4000), slice(4000, count))
    ])
    assert np.array_equal(whole, chunked)


if __name__ == "__main__":
    import gpu

    import bpy

    if bpy.app.background:
        gpu.init()

    for name, case in sorted(globals().items()):
        if name.startswith("test_"):
            case()
            print(f"ok  {name}")
    print("all good")
