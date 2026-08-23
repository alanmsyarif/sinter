# Sinter

Quad retopology for raw photogrammetry, without a Cycles bake. Blender 5.0+.

## Install

Extensions ▸ Install from Disk ▸ pick `sinter-0.2.9.zip`.
Panel appears at **3D View ▸ N ▸ Sinter**.

## What it does

| Stage | Why |
|---|---|
| Voxelize | OpenVDB level set ignores vertex identity, so unmerged vertices, self-intersections, flipped normals, and duplicate shells stop mattering |
| Hygiene | Collapses sliver faces the level set leaves where two sheets nearly touch, then drops disconnected shells below a size ratio: turntable, ground plane, background fragments. Both are required, and both present as a manifold complaint from QuadriFlow if skipped |
| QuadriFlow | Quads at the requested face count |
| Reproject | Shrinkwrap back onto the original scan, distance-clamped. Recovers detail voxelization ate and restores UV correspondence. Vertices past the clamp are marked `sinter_invented` |
| Unwrap | Smart UV Project on the quad mesh. Few, large charts |
| Repack | Every scan triangle is drawn at its new atlas position, sampling its own native texels. Edge dilation is a GPU pass over the finished atlas |
| Normals | Optional tangent-space normal map, from the same raster carrying world normals instead of UVs |

## Running it

Press **Sinter: Voxel to Quad**. The status bar shows the current stage and a progress
readout; **Esc** cancels and removes the half-built object, leaving the scan untouched.

Cancellation lands between stages, not inside one. QuadriFlow, the Remesh modifier and
Smart UV Project are blocking calls that Python cannot interrupt, so pressing Esc during
QuadriFlow takes effect when it returns — which at a fine voxel size can be a minute or
more. The viewport stays usable in the gaps.

Every stage prints timings and counts to the console.

## Bringing your own retopo

Point **Retopo** at a mesh and Sinter skips voxelize, hygiene and QuadriFlow entirely,
starting at reproject. Use it when the retopology came from somewhere else — ZBrush,
Instant Meshes, a hand-built cage — and all you want from Sinter is the surface fit and
the texture. Your mesh is never modified; the run works on a copy.

What still runs: **reproject** (shrinkwrap onto the scan, distance-clamped, invented
vertices flagged), **unwrap**, **repack**, **normals**. Clamp distance is still
`Clamp x Voxel Size`, so with no voxelize stage in the run, Voxel Size is just the
scale knob that dial reads from.

The retopo has to sit on the scan. A mesh imported from another application usually
does not: exporters and importers each apply their own axis convention, and nothing
downstream notices. Misaligned, reproject finds no surface within the clamp and flags
the whole mesh invented, the UV pull lands on nothing, and the atlas comes out at 1%
coverage — which reads as a texture bug. Sinter measures the fit before it starts and
refuses the run instead, naming the distance. Apply transforms on both objects if it
does.

Measured on a 126k-quad retopo against the 897k-triangle squid, 4K atlas, no normal
bake: 7.0s end to end, 93.5% atlas coverage, 981 of 125,992 vertices invented.

If you want *only* the reproject and none of the texture work, you do not need Sinter
at all — it is a Shrinkwrap modifier with Project mode, both directions, no axis, and
Project Limit set to your clamp. See `reproject_to_scan` in `core.py`.


## Skipping quadrangulation

**Target Faces 0** runs voxelize, reproject, unwrap and repack, and leaves QuadriFlow
out. The result is the voxel mesh itself: dense, triangulated, no edge flow — and every
feature QuadriFlow would have shredded still there, because nothing ever reduced it.

This is the escape hatch for subjects a uniform quad field cannot hold: arms, fins,
ropes, leaves, the sucker flanges down a squid's arms. Measured on that squid at voxel
0.02, 4K atlas, no normal bake:

| | with QuadriFlow (200k) | Target Faces 0 |
|---|---|---|
| faces | 128,171 quads | 311,475 |
| time | ~5 min | **6.8s** |
| thin features | flanges torn into fins | intact |
| atlas coverage | ~50% | 13.8% at the default Straddle Reject, **96% with it raised** |

The catch is in the atlas, not the geometry. Smart UV Project on a voxel mesh makes
charts about the size of the scan's own triangles, and Straddle Reject — which exists to
drop triangles spanning a new chart seam — then reads most of the scan as straddlers.
At the default 4.0 it threw away 20% of the triangles and 80% of the atlas. **Raise
Straddle Reject well past its slider (type 1000) when Target Faces is 0**; there are no
coarse charts left for a triangle to straddle.

Even packed, the charts are tiny and numerous, so a 4K atlas here holds far less usable
detail per surface area than a 4K atlas over quads. Use this mode when the geometry is
the deliverable and the texture is a bonus, not the other way round.

## Why the texture is repacked and not reused

A raw photogrammetry atlas has per-triangle-cluster charts. A coarse quad covers many
disjoint charts, and one UV set cannot reference disjoint regions from a single face.
Keeping the original image is not a quality trade-off, it is impossible.

What Sinter avoids is the **bake**: no cage, no ray casting, no render engine. One draw
call per source texture page. Because each source triangle blits its own texels,
interpolation never crosses an old chart boundary, so source fragmentation cannot smear.

## The normal map

Same idea, one step further. The scan's triangles are drawn at their new atlas position
carrying their world normals, and two more passes lay the quad mesh's tangent frame over
the same atlas. Converting one to the other is then arithmetic.

This inverts a conventional bake. Nothing is projected outward from the low-poly surface
hunting for the high one, so there is no cage to tune and no ray that misses. The cost is
the same one the colour blit pays: triangles that straddle a new chart seam are rejected
and dilation covers the band they leave.

Output is a second image, `<atlas name>_normal`, forced to Non-Color and wired through a
Normal Map node when **Build Material** is on. OpenGL green convention.

Where reprojection hit the clamp, the surface is voxel invention and has no true normal.
Those texels are written flat rather than given a plausible-looking guess.

**The result is shaded smooth before the bake, on purpose.** A tangent-space map is
written against the low-poly's own corner normals, so the two only cancel if the mesh
is shaded the same way at render time as it was at bake time. Voxel remesh output is
flat, and retopo arriving from other applications usually is too — bake against that
and the map absorbs the per-face normal jumps, which stay invisible while the mesh is
flat-shaded and appear as a triangle-by-triangle mosaic the moment anyone shades it
smooth. Measured on a 40k-face retopo at 8K: a 24-32 texel mosaic across every chart,
edge energy 0.00261 against 0.00147 once the frame is smooth. Sharp edges and custom
split normals are left alone — the renderer honours those too, so map and mesh still
agree.

## Settings that matter

- **Voxel Size** — features thinner than this vanish. The single most consequential dial,
  and the counter-intuitive one: *coarser is usually better here*. It sets how big the
  mesh QuadriFlow has to chew, which is what drives QuadriFlow's runtime, while
  Target Faces sets the quad size that decides quality. Detail lost to a coarse voxel is
  put back by reproject and the normal map; time lost to a fine one is not. On a squid
  at a 200k target: voxel 0.01 hands QuadriFlow 1.26M faces, voxel 0.02 hands it 311k
  (316s), voxel 0.05 hands it 47k (221s) and gives the *cleanest* arms of the three,
  because the sub-quad flanges it cannot resolve are gone before it ever sees them.
- **Clamp** — reprojection limit as a multiple of voxel size. Also defines what counts as
  invented geometry.
- **Straddle Reject** — drops scan triangles crossing a *new* chart seam, which would
  otherwise streak across the atlas. They leave a thin band that dilation covers. Lower
  rejects more.
- **Target Faces** — also decides the smallest feature that survives. QuadriFlow's
  density is uniform, and it cannot wrap a tube thinner than about two quads: it
  flattens those into ribbons with fins instead. Quad size is roughly
  `sqrt(surface area / target)`, and 4x the target halves it. Sinter prints a warning
  naming the number when a run comes out that way.
  naming the number when a run comes out that way. **Set it to 0 to skip QuadriFlow
  altogether** and unwrap the voxel mesh as it is — see *Skipping quadrangulation*.
- **Preserve Sharp** — off by default, and worth leaving off for anything organic. The
  input QuadriFlow sees is a voxel level set, so its "sharp features" are mostly
  staircase artifacts. On a scanned squid it turned the arms into faces 54x the median
  quad, against 12x with it off.
- **Bake Normal Map** — captures the surface detail the quads cannot hold. Costs a second
  image and about three more atlas-sized buffers, so it is the first thing to turn off if
  a large atlas runs you out of memory.
- **Angle Limit / Island Margin** — the two that decide how much of the atlas is used at
  all. A voxel-derived quad mesh is bumpy at the quad scale, so Smart UV Project splits it
  into thousands of islands, and a margin specified as a fraction of the atlas then eats
  most of it. On a 40k-quad mushroom at 2K, the old defaults (66°, 0.005) covered 8.5% of
  the atlas; 89° with 0.002 covers 29.5%, and 0.0005 covers 43.8%. Keep the margin above
  roughly `Dilate ÷ Atlas Size` or dilation will bleed between neighbouring islands.
- **Atlas Size** — a photogrammetry atlas has wildly varying texel density. If the result
  looks soft, this is usually why, not the blit.

## Known limits

- **Open surfaces** (a wall, a facade) come back from voxelization as a thin closed shell
  with a backside. The backside gets textured from whatever was nearest. Inherent to the
  method; delete backfaces or skip voxelization for open input.
- **Thin appendages shred.** Arms, ropes, fins, leaves: anything thinner than roughly two
  quads comes back as a flat ribbon with fins along it, because a uniform quad field has
  no room for a ring of quads around it. Voxelization is not the culprit — a 12.75-unit
  squid at voxel 0.02 keeps every arm and sucker, and QuadriFlow is what loses them. The
  dial is Target Faces: on that squid, 50k gave 0.042 quads and flattened the arms, 200k
  gave 0.022 and kept them as tubes with the sucker rows intact. The last of the tips
  (0.036 thick) shredded at both. Trim them or accept them.
- **The scan's own normal map cannot be carried over.** The geometry changed, so a
  tangent-space map authored against the old surface is meaningless on the new one. The
  normal map Sinter bakes is a fresh one derived from the scan's *geometry*; that is a
  different operation from reusing the old texture, which remains impossible.
- **A normal map cannot fix a silhouette.** Detail comes back, profiles do not. If edges
  read as too coarse, raise Target Faces rather than the atlas size.
- **Memory.** The colour readback is roughly 1 GB of float32 at 8K. The normal bake holds
  three more buffers of the same size — about 3 GB at 8K, 800 MB at 4K. Dilation adds
  VRAM rather than RAM: three RGBA16F atlases, 1.6 GB at 8K.
- **Junk within a voxel of the subject** is fused before the hygiene stage can see it.
  Remove obvious background geometry by hand first.
- **Esc during a long stage waits for that stage.** See *Running it*.

## Performance

Measured on a 918k-triangle scan, voxel 0.01, 4K atlas, normal bake on:

| stage | time |
|---|---|
| voxelize | ~4s |
| hygiene | ~5s |
| **quadriflow** | **~58s** |
| reproject + unwrap | <1s |
| repack + normals | ~5s |

The repack row was re-measured after the GPU dilation change, on synthetic input at the
same atlas size; the rest of the table is from the original scan run. Repack's only
triangle-dependent parts are the UV pull and the colour raster, 0.3s together at 65k
triangles.

QuadriFlow dominates, and its minute is not reducible from an add-on. It is a blocking
call inside Blender, and Blender's own background-job path for it cannot be driven from
Python: invoked that way it returns immediately and then never completes. So Blender will
grey out and Windows will say "not responding" for roughly that minute. Nothing is wrong.

Its cost climbs steeply with both dials. On a 311k-face voxel mesh from a 12.75-unit
squid: 38s at a 50k target, 235s at 150k, 316s at 200k, and over 40 minutes at 400k,
where it was killed rather than waited out. Input size multiplies all of it — the same
scan at voxel 0.01 hands QuadriFlow 1.26M faces instead of 311k. Voxel Size is the
cheaper dial: it only has to resolve the scan, because reproject puts the detail back
afterwards. Sinter warns before the wait when the input passes 750k faces.

Repack scales with atlas area, not triangle count — everything except the initial raster
is per-texel. On an RTX 4060 Laptop: 4K colour only ~0.9s, 4K with the normal bake ~5s,
8K with the normal bake ~21s. The slowest part left is the tangent-space encode, which is
numpy over every covered texel.

Dilation used to be that part, and much worse: as numpy it rolled the whole atlas eight
times per iteration, 62s per pass at 4K and roughly 250s at 8K, run twice when a normal
map is baked, allocating gigabytes on the way. On a 16 GB machine an 8K bake went to swap
and Blender stopped responding for minutes. It is now a GPU ping-pong pass: 0.16s at 4K,
0.58s at 8K, same result to within RGBA16F rounding.

Peak memory is around 8 GB on that input, most of it Blender's own OpenVDB grid during
voxelize (about 2.7 GB) and the hygiene bmesh (about 1.2 GB), neither of which the
add-on controls. A coarser Voxel Size is the only real lever, and it changes the result.

## Verifying it is worth it

Bake the same pair the old way (Cycles, selected to active, cage tuned) and difference the
two images. The blit should be at least as sharp, because it copies texels instead of
ray-sampling through a cage. If it is not, the premise is weaker than it looks.

## Status

Run against **Blender 5.1.0 and 5.2.0 LTS** on real photogrammetry input, not just
compiled. The full pipeline completes, including the GPU raster passes, and the baked
normal map decodes back to the normals that went into it (median error 0.000°).

Covered by tests in the repository: the stage decomposition and cancellation, and the
tangent-space maths, including handedness, green-channel direction, non-uniform scale and
mirrored transforms. `test_blit.py` pins the GPU dilation against the numpy flood it
replaced and the per-texel independence the chunked normal encode relies on — run it with
`blender -b --python test_blit.py`.

Not covered: whether Esc routes correctly from a real keypress, which needs a human, and
whether the result looks right under light, which is a judgement call. A small pre-existing
memory leak (2 blocks, ~2.5 KB) is reported by Blender on quit after any run; it predates
the normal bake and is harmless.
