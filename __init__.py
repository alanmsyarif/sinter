"""Sinter - quad retopology for raw photogrammetry, without a Cycles bake.

Pipeline
    voxelize   OpenVDB level set. Ignores vertex identity, so unmerged vertices,
               self-intersections, and duplicate shells stop mattering. Also the
               only reliable way to hand QuadriFlow input it will not choke on.
    hygiene    Drop disconnected shells below a size ratio: turntable, ground,
               background fragments.
    quadify    QuadriFlow to the requested face count.
    reproject  Shrinkwrap back onto the original scan, distance-clamped. Recovers
               the detail voxelization ate and restores UV correspondence. Vertices
               beyond the clamp are marked invented.
    unwrap     Fresh Smart UV Project on the quad mesh. Few, large charts.
    repack     Draw every scan triangle at its new atlas position, sampling its own
               native texels. Chart fragmentation in the source atlas cannot smear,
               because interpolation never crosses an old chart boundary.

Why the texture is repacked rather than reused
    A raw photogrammetry atlas has per-triangle-cluster charts. A coarse quad covers
    many disjoint charts, and one UV set cannot reference disjoint regions from a
    single face. Keeping the original image is not a quality trade-off, it is
    impossible. What Sinter avoids is the bake: no cage, no ray casting, no render
    engine, one draw call per source texture page.

Blender 5.x.
"""

from . import ops, props, ui

# props first: the panels and operators read Scene.sinter.
_MODULES = (props, ops, ui)


def register():
    for module in _MODULES:
        module.register()


def unregister():
    for module in reversed(_MODULES):
        module.unregister()
