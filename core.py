"""Mesh stages: voxelize, clean, quadrangulate, reproject, unwrap.

Every stage leaves the source scan untouched. Modifiers are added, evaluated, and
removed; nothing is applied in place on the user's data.
"""

import numpy as np

import bmesh
import bpy

INVENTED_ATTR = "sinter_invented"

# Shortest edge QuadriFlow will tolerate. Measured against its manifold pre-check.
SLIVER_LIMIT = 1e-4


class SinterError(RuntimeError):
    """Stage failed for a reason worth showing the user."""


# ----------------------------------------------------------------------------
# helpers
# ----------------------------------------------------------------------------

def _mesh_from_eval(obj, name):
    """Bake obj's current modifier stack into a fresh, independent object."""
    depsgraph = bpy.context.evaluated_depsgraph_get()
    eval_obj = obj.evaluated_get(depsgraph)
    mesh = bpy.data.meshes.new_from_object(
        eval_obj, preserve_all_data_layers=True, depsgraph=depsgraph
    )
    mesh.name = f"{name}_mesh"
    new_obj = bpy.data.objects.new(name, mesh)
    new_obj.matrix_world = obj.matrix_world.copy()
    collection = obj.users_collection[0] if obj.users_collection else bpy.context.collection
    collection.objects.link(new_obj)
    return new_obj


def _replace_mesh_from_eval(obj):
    """Collapse obj's modifier stack into its own mesh data, in place."""
    depsgraph = bpy.context.evaluated_depsgraph_get()
    new_mesh = bpy.data.meshes.new_from_object(
        obj.evaluated_get(depsgraph), preserve_all_data_layers=True, depsgraph=depsgraph
    )
    old_mesh = obj.data
    obj.modifiers.clear()
    obj.data = new_mesh
    new_mesh.name = old_mesh.name
    if old_mesh.users == 0:
        bpy.data.meshes.remove(old_mesh)


class _Selection:
    """Make one object the sole active selection, then put things back."""

    def __init__(self, obj):
        self.obj = obj

    def __enter__(self):
        view_layer = bpy.context.view_layer
        self.prev_active = view_layer.objects.active
        self.prev_selected = [o for o in bpy.context.selected_objects]
        for o in self.prev_selected:
            o.select_set(False)
        self.obj.select_set(True)
        view_layer.objects.active = self.obj
        return self.obj

    def __exit__(self, *exc):
        view_layer = bpy.context.view_layer
        self.obj.select_set(False)
        for o in self.prev_selected:
            try:
                o.select_set(True)
            except ReferenceError:
                pass
        try:
            view_layer.objects.active = self.prev_active
        except ReferenceError:
            pass
        return False


# ----------------------------------------------------------------------------
# stages
# ----------------------------------------------------------------------------

def adopt(obj, name):
    """Independent copy of a mesh someone else built, ready to be worked on.

    Same promise the voxelize path makes about the scan: the object the user points at
    is never modified, so a reproject that goes wrong costs them nothing.
    """
    mesh = obj.data.copy()
    mesh.name = f"{name}_mesh"
    copy = bpy.data.objects.new(name, mesh)
    copy.matrix_world = obj.matrix_world.copy()
    collection = obj.users_collection[0] if obj.users_collection else bpy.context.collection
    collection.objects.link(copy)
    return copy


def check_aligned(quad, scan, samples=200, tolerance=0.02):
    """Refuse a retopo that is not sitting on the scan.

    A mesh retopologised in another application arrives with whatever transform the
    exporter felt like, and Blender's importers add their own axis conventions on top.
    Misaligned, every stage downstream still runs: reproject finds nothing within the
    clamp and marks the whole mesh invented, the UV pull lands on nothing, and the
    atlas comes out at one percent coverage. All of that looks like a texture bug.
    Measured on a retopo left in the wrong frame: 93% of vertices invented, 1.1%
    coverage, no error anywhere.

    Cheap because it only needs a verdict: a couple of hundred vertices against the
    scan's own BVH.
    """
    vertices = quad.data.vertices
    if not vertices:
        raise SinterError(f"'{quad.name}' has no geometry")

    size = max(scan.dimensions)
    if size <= 0.0:
        return

    to_scan = scan.matrix_world.inverted() @ quad.matrix_world
    step = max(1, len(vertices) // samples)
    distances = []
    for index in range(0, len(vertices), step):
        point = to_scan @ vertices[index].co
        hit, location, _normal, _index = scan.closest_point_on_mesh(point)
        if hit:
            distances.append((location - point).length)

    if not distances:
        raise SinterError(f"nothing on '{scan.name}' is reachable from '{quad.name}'")

    distances.sort()
    median = distances[len(distances) // 2]
    if median > tolerance * size:
        raise SinterError(
            f"'{quad.name}' does not sit on '{scan.name}': its vertices are a median "
            f"{median:.3f} from the scan surface, {median / size * 100:.0f}% of the "
            f"model's size. Match its transform to the scan (Object > Apply > All "
            f"Transforms on both usually does it) and run again"
        )


def voxelize(scan, voxel_size, adaptivity, name):
    """OpenVDB level set remesh.

    This is the stage that makes raw photogrammetry usable: a level set has no
    concept of vertex identity, so unmerged vertices, self-intersections, flipped
    normals, and duplicate shells all stop mattering. Output is manifold, which is
    also what QuadriFlow needs in order not to fall over.

    Open surfaces come back as a thin closed shell with a backside. That is inherent
    to the method, not a bug here.
    """
    mod = scan.modifiers.new("sinter_voxel", 'REMESH')
    mod.mode = 'VOXEL'
    mod.voxel_size = voxel_size
    mod.adaptivity = adaptivity
    mod.use_smooth_shade = False
    try:
        bpy.context.view_layer.update()
        return _mesh_from_eval(scan, name)
    finally:
        scan.modifiers.remove(mod)


def drop_small_parts(obj, min_ratio):
    """Delete disconnected shells below min_ratio of the largest, by vertex count.

    Run on the voxelized mesh, not the raw scan: the scan can carry thousands of
    fragments and tens of millions of vertices, while the voxel output is small
    enough for a Python traversal. Junk that sat within a voxel of the subject has
    already been fused by then and cannot be recovered here.
    """
    if min_ratio <= 0.0:
        return 0

    bm = bmesh.new()
    bm.from_mesh(obj.data)
    bm.verts.ensure_lookup_table()

    seen = bytearray(len(bm.verts))
    components = []
    for vert in bm.verts:
        if seen[vert.index]:
            continue
        stack = [vert]
        seen[vert.index] = 1
        group = []
        while stack:
            current = stack.pop()
            group.append(current)
            for edge in current.link_edges:
                other = edge.other_vert(current)
                if not seen[other.index]:
                    seen[other.index] = 1
                    stack.append(other)
        components.append(group)

    if len(components) < 2:
        bm.free()
        return 0

    biggest = max(len(g) for g in components)
    doomed = [v for g in components if len(g) < min_ratio * biggest for v in g]
    dropped = sum(1 for g in components if len(g) < min_ratio * biggest)

    if doomed:
        bmesh.ops.delete(bm, geom=doomed, context='VERTS')
        bm.to_mesh(obj.data)
        obj.data.update()
    bm.free()
    return dropped


def heal_slivers(obj, voxel_size):
    """Collapse the near-degenerate geometry the level set leaves at pinch points.

    Where two surface sheets pass within a fraction of a voxel of each other, OpenVDB
    emits faces whose corners sit microns apart. Nothing standard flags them: the mesh
    is closed, every edge has exactly two faces, no vertex is a bowtie, and
    mesh.validate() reports no change. QuadriFlow refuses the mesh anyway, and blames
    it on manifoldness. Collapsing the slivers is what actually lets it run.

    Must happen before drop_small_parts: dissolving can punch holes in the junk shells,
    and those holes are their own reason for QuadriFlow to bail.
    """
    # Measured, not guessed: QuadriFlow refuses meshes carrying edges shorter than
    # about 1e-4 regardless of the voxel size that produced them. Scaling this purely
    # by voxel size left slivers behind on anything finer than 0.01 and the remesh
    # was rejected. The cap only bites on genuinely small scenes, where a flat 1e-4
    # would be a sizeable fraction of a voxel and would eat real geometry.
    dist = min(SLIVER_LIMIT, voxel_size * 0.025)
    bm = bmesh.new()
    bm.from_mesh(obj.data)
    before = len(bm.faces)
    bmesh.ops.dissolve_degenerate(bm, dist=dist, edges=bm.edges)
    removed = before - len(bm.faces)
    bm.to_mesh(obj.data)
    bm.free()
    obj.data.update()
    return removed


def _rejection_stats(obj):
    """What QuadriFlow is likely objecting to, in the terms it will not tell you."""
    bm = bmesh.new()
    bm.from_mesh(obj.data)
    bm.verts.ensure_lookup_table()

    seen = bytearray(len(bm.verts))
    shells = 0
    for vert in bm.verts:
        if seen[vert.index]:
            continue
        shells += 1
        stack = [vert]
        seen[vert.index] = 1
        while stack:
            current = stack.pop()
            for edge in current.link_edges:
                other = edge.other_vert(current)
                if not seen[other.index]:
                    seen[other.index] = 1
                    stack.append(other)

    stats = {
        "shells": shells,
        "boundary": sum(1 for e in bm.edges if len(e.link_faces) == 1),
        "overused": sum(1 for e in bm.edges if len(e.link_faces) > 2),
        "wire": sum(1 for e in bm.edges if not e.link_faces),
        "slivers": sum(1 for e in bm.edges if e.calc_length() < 1e-4),
        "faces": len(bm.faces),
    }
    bm.free()
    return stats


def quadrangulate(obj, target_faces, preserve_sharp, preserve_boundary, seed):
    """QuadriFlow, via the built-in operator. Operates in place on obj."""
    # Said before the wait, not after it. QuadriFlow is a blocking call with no
    # progress and no way to interrupt it, so a big input reads as a hung Blender.
    # Measured on a 311k-face voxel mesh: 38s at 50k target, 316s at 200k, over 40
    # minutes at 400k. Input size multiplies all of that.
    faces = len(obj.data.polygons)
    if faces > 750_000:
        print(
            f"[sinter] quadriflow input is {faces:,} faces at a {int(target_faces):,} "
            "target. This is a blocking call: Blender will stop responding until it "
            "returns, and that can be tens of minutes at this size. A coarser Voxel "
            "Size is the cheapest way down — reproject puts the scan's detail back "
            "afterwards either way."
        )
    with _Selection(obj):
        try:
            result = bpy.ops.object.quadriflow_remesh(
                mode='FACES',
                target_faces=int(target_faces),
                use_mesh_symmetry=False,
                use_preserve_sharp=bool(preserve_sharp),
                use_preserve_boundary=bool(preserve_boundary),
                smooth_normals=False,
                seed=int(seed),
            )
        except (RuntimeError, TypeError) as exc:
            raise SinterError(f"QuadriFlow failed: {exc}") from exc
    if 'FINISHED' not in result:
        # CANCELLED means Blender rejected the mesh before solving anything. It is
        # always the manifold-and-consistent-normals gate, never the face count: the
        # operator returns identically for targets from 16 to 500000. Saying
        # otherwise sends people to a dial that cannot move this.
        s = _rejection_stats(obj)
        raise SinterError(
            "QuadriFlow rejected the mesh before remeshing (Blender: needs to be "
            "manifold with consistently wound normals). Target face count is not the "
            f"cause. Mesh has {s['faces']:,} faces, {s['shells']} disconnected shells, "
            f"{s['slivers']:,} sliver edges, {s['boundary']:,} boundary edges, "
            f"{s['overused']:,} edges on 3+ faces. Raise Voxel Size, or lower "
            "'Drop Parts Below' so fewer shells survive."
        )
    _report_shredding(obj)
    return len(obj.data.polygons)


def _report_shredding(obj):
    """Say when QuadriFlow met a feature it could not wrap.

    Its density is uniform. A tube thinner than about two quads has no room for a
    ring of them, so instead of failing it flattens the feature into a ribbon and
    leaves fins along the edge — the arms of a scanned cephalopod, a rope, a fin, a
    leaf. The result reads as corrupt geometry rather than as a resolution limit,
    and nothing else in the pipeline is going to mention it, so it is worth one
    line naming the dial that moves it.

    Cheap enough to run unconditionally: one pass over the edge lengths.
    """
    mesh = obj.data
    if not mesh.edges:
        return

    pairs = np.empty(len(mesh.edges) * 2, dtype=np.int32)
    mesh.edges.foreach_get("vertices", pairs)
    co = np.empty(len(mesh.vertices) * 3, dtype=np.float32)
    mesh.vertices.foreach_get("co", co)
    corners = co.reshape(-1, 3)[pairs.reshape(-1, 2)]
    lengths = np.linalg.norm(corners[:, 0] - corners[:, 1], axis=1)

    median = float(np.median(lengths))
    if median <= 0.0:
        return
    stretched = int((lengths > 3.0 * median).sum())
    if stretched < 0.005 * len(lengths):
        return

    print(
        f"[sinter] warning: {stretched:,} edges ({100.0 * stretched / len(lengths):.1f}%) "
        f"run past 3x the median quad ({median:.4f}). QuadriFlow cannot wrap a feature "
        f"thinner than roughly {2 * median:.3f}; those come out as flat ribbons with "
        f"fins. Raise Target Faces to fix it — 4x the count halves the quad."
    )


def reproject_to_scan(quad, scan, clamp):
    """Pull the quad mesh back onto the true scan surface, distance-limited.

    Shrinkwrap PROJECT along vertex normals in both directions, with project_limit
    as the clamp. Vertices whose nearest scan surface is further than the clamp are
    left sitting on the voxel approximation, which is exactly the geometry the scan
    never had.
    """
    mod = quad.modifiers.new("sinter_reproject", 'SHRINKWRAP')
    mod.target = scan
    mod.wrap_method = 'PROJECT'
    mod.wrap_mode = 'ON_SURFACE'
    mod.use_negative_direction = True
    mod.use_positive_direction = True
    mod.use_project_x = False
    mod.use_project_y = False
    mod.use_project_z = False
    # cull_face stays off on purpose. Culling back faces looks like the fix for a ray
    # punching through a thin arm to the far wall, and it does cut those, but half the
    # quad vertices sit just inside the scan surface and their correct hit is a back
    # face too. Measured on a squid at voxel 0.05: culling moved the mean distance to
    # the scan from 0.0004 to 0.0030 and the median from 0 to 0.001, to save 0.2% of
    # the stretched edges. Detail recovery is the whole point of this stage.
    mod.project_limit = clamp
    bpy.context.view_layer.update()
    _replace_mesh_from_eval(quad)


def mark_invented(quad, scan, clamp):
    """Flag quad vertices with no scan surface within clamp distance.

    Written as a BOOLEAN point attribute so it survives into geometry nodes and the
    shader, and so the repack stage can decide what to paint there.
    """
    mesh = quad.data
    existing = mesh.attributes.get(INVENTED_ATTR)
    if existing is not None:
        mesh.attributes.remove(existing)
    attr = mesh.attributes.new(INVENTED_ATTR, 'BOOLEAN', 'POINT')

    quad_matrix = quad.matrix_world
    scan_matrix = scan.matrix_world
    scan_inverse = scan_matrix.inverted()

    values = []
    for vert in mesh.vertices:
        world = quad_matrix @ vert.co
        hit, location, _normal, _index = scan.closest_point_on_mesh(scan_inverse @ world)
        if not hit:
            values.append(True)
            continue
        values.append(((scan_matrix @ location) - world).length > clamp)

    attr.data.foreach_set("value", values)
    return sum(values)


def shade_smooth(obj):
    """Make every face smooth before a tangent-space bake.

    The frame the normal map is written against is the mesh's own corner normals. On a
    flat-shaded mesh those are constant per face and jump at every face edge, so the
    map ends up carrying the low-poly's faceting: render it flat and the two cancel,
    shade it smooth and every triangle shows as a cell. Voxel remesh output is flat,
    and so is most retopo arriving from elsewhere, which makes this the default trap
    rather than the corner case. Measured on a 40k-face squid retopo at 8K: the
    faceting is a 24-32 texel mosaic across every chart.

    Sharp edges and custom split normals are left alone. Those are shading the
    renderer will honour too, so the map and the mesh still agree.
    """
    mesh = obj.data
    sharp = mesh.attributes.get("sharp_face")
    if sharp is not None:
        mesh.attributes.remove(sharp)
    smooth = np.ones(len(mesh.polygons), dtype=bool)
    mesh.polygons.foreach_set("use_smooth", smooth)
    mesh.update()


def unwrap(quad, uv_name, angle_limit, island_margin):
    """Fresh Smart UV Project on the quad mesh.

    The new atlas wants few, large charts. Source chart fragmentation is handled by
    the repack stage, but every new chart seam costs a band of rejected triangles,
    so a lower angle limit is usually the better trade here.
    """
    mesh = quad.data
    existing = mesh.uv_layers.get(uv_name)
    if existing is not None:
        mesh.uv_layers.remove(existing)
    mesh.uv_layers.new(name=uv_name)
    mesh.uv_layers.active = mesh.uv_layers[uv_name]

    with _Selection(quad):
        bpy.ops.object.mode_set(mode='EDIT')
        try:
            bpy.ops.mesh.select_all(action='SELECT')
            bpy.ops.uv.smart_project(
                angle_limit=angle_limit,
                island_margin=island_margin,
                correct_aspect=True,
                scale_to_bounds=False,
            )
        finally:
            bpy.ops.object.mode_set(mode='OBJECT')


def build_material(quad, image, uv_name, normal_image=None):
    """Principled material wired to the repacked atlas through the new UV layer."""
    material = bpy.data.materials.new(f"{quad.name}_mat")
    material.use_nodes = True
    tree = material.node_tree
    nodes, links = tree.nodes, tree.links

    principled = next((n for n in nodes if n.type == 'BSDF_PRINCIPLED'), None)
    if principled is None:
        principled = nodes.new('ShaderNodeBsdfPrincipled')

    uv_node = nodes.new('ShaderNodeUVMap')
    uv_node.uv_map = uv_name
    uv_node.location = (principled.location.x - 700, principled.location.y)

    tex_node = nodes.new('ShaderNodeTexImage')
    tex_node.image = image
    tex_node.location = (principled.location.x - 500, principled.location.y)

    links.new(uv_node.outputs["UV"], tex_node.inputs["Vector"])
    links.new(tex_node.outputs["Color"], principled.inputs["Base Color"])

    if normal_image is not None:
        normal_tex = nodes.new('ShaderNodeTexImage')
        normal_tex.image = normal_image   # already Non-Color; re-assigning clears it
        normal_tex.location = (principled.location.x - 500, principled.location.y - 350)

        normal_map = nodes.new('ShaderNodeNormalMap')
        normal_map.uv_map = uv_name
        normal_map.location = (principled.location.x - 250, principled.location.y - 350)

        links.new(uv_node.outputs["UV"], normal_tex.inputs["Vector"])
        links.new(normal_tex.outputs["Color"], normal_map.inputs["Color"])
        links.new(normal_map.outputs["Normal"], principled.inputs["Normal"])

    quad.data.materials.clear()
    quad.data.materials.append(material)
    return material
