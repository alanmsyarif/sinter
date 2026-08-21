# Sinter

Quad retopology for raw photogrammetry, without a Cycles bake. Blender 5.x.

## Install

Extensions ▸ Install from Disk ▸ pick `sinter-0.1.0.zip`.
Panel appears at **3D View ▸ N ▸ Sinter**.

## What it does

| Stage | Why |
|---|---|
| Voxelize | OpenVDB level set ignores vertex identity, so unmerged vertices, self-intersections, flipped normals, and duplicate shells stop mattering. Also the only reliable way to feed QuadriFlow input it will not choke on |
| Hygiene | Collapses sliver faces the level set leaves where two sheets nearly touch, then drops disconnected shells below a size ratio: turntable, ground plane, background fragments. Both are required: QuadriFlow refuses a mesh with either, and reports both as a manifold problem |
| QuadriFlow | Quads at the requested face count |
| Reproject | Shrinkwrap back onto the original scan, distance-clamped. Recovers detail voxelization ate and restores UV correspondence. Vertices past the clamp are marked `sinter_invented` |
| Unwrap | Smart UV Project on the quad mesh. Few, large charts |
| Repack | Every scan triangle is drawn at its new atlas position, sampling its own native texels |
| Normals | Optional tangent-space normal map. The same raster, carrying the scan's world normals instead of its UVs, resolved against the quad mesh's tangent frame |

## Why the texture is repacked and not reused

A raw photogrammetry atlas has per-triangle-cluster charts. A coarse quad covers many
disjoint charts, and one UV set cannot reference disjoint regions from a single face.
Keeping the original image is not a quality trade-off, it is impossible.

What Sinter avoids is the **bake**: no cage, no ray casting, no render engine. One draw
call per source texture page. Because each source triangle blits its own texels,
interpolation never crosses an old chart boundary, so source fragmentation cannot smear.

## Settings that matter

- **Voxel Size** — features thinner than this vanish. The single most consequential dial.
- **Clamp** — reprojection limit as a multiple of voxel size. Also defines what counts as
  invented geometry.
- **Straddle Reject** — drops scan triangles crossing a *new* chart seam, which would
  otherwise streak across the atlas. They leave a thin band that dilation covers. Lower
  rejects more.
- **Bake Normal Map** — captures the scan's surface detail the quads cannot hold. Costs a
  second image and about three more atlas-sized buffers, so it is the setting to turn off
  first if 8K runs you out of memory. Silhouettes are still quad-limited; a normal map
  cannot fix a profile.
- **Atlas Size** — a photogrammetry atlas has wildly varying texel density. If the result
  looks soft, this is usually why, not the blit.

## Known limits

- **Open surfaces** (a wall, a facade) come back from voxelization as a thin closed shell
  with a backside. The backside gets textured from whatever was nearest. Inherent to the
  method; delete backfaces or skip voxelization for open input.
- **The scan's own normal map cannot be carried over.** The geometry changed, so a
  tangent-space map authored against the old surface is meaningless on the new one.
  Sinter bakes a *fresh* one instead, from the scan's geometry (see below); that is a
  different operation from reusing the old texture, which remains impossible.
- **8K readback** allocates roughly 1 GB of float32. Expect a pause.
- **Junk within a voxel of the subject** is fused before the hygiene stage can see it.
  Remove obvious background geometry by hand first.

## Verifying it is worth it

Bake the same pair the old way (Cycles, selected to active, cage tuned) and difference the
two images. The blit should be at least as sharp, because it copies texels instead of
ray-sampling through a cage. If it is not, the premise is weaker than it looks.

## Status

Written against the Blender 5.x API but **not yet run in Blender**. Every module compiles
and passes a static check; the runtime path is unverified. Watch the console, every stage
prints timings and counts.
