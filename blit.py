"""GPU raster texture repack. No ray casting, no cage, no render engine.

The scan's photogrammetry atlas cannot be reused directly: its charts are
per-triangle-cluster, so a coarse quad covers many disjoint charts and no single UV
set can reference them. A new atlas is unavoidable. What is avoidable is the bake.

Instead of sampling the scan through a cage, every scan triangle is drawn at its own
position in the new atlas and samples its own native texels. Interpolation never
crosses an old chart boundary, so source fragmentation is irrelevant.
"""

import numpy as np

import bpy
import gpu
from gpu_extras.batch import batch_for_shader

from .core import INVENTED_ATTR, SinterError

# ----------------------------------------------------------------------------
# shaders
# ----------------------------------------------------------------------------

# Alpha is forced to 1.0 so it doubles as an unambiguous coverage mask; the scan's
# own alpha channel is not meaningful here.

_BLIT_VERT = """
void main()
{
    uv_old = uv_old_in;
    gl_Position = vec4(pos_new_uv * 2.0 - 1.0, 0.0, 1.0);
}
"""

_BLIT_FRAG = """
void main()
{
    FragColor = vec4(texture(src_tex, uv_old).rgb, 1.0);
}
"""

_MASK_VERT = """
void main()
{
    flag = flag_in;
    gl_Position = vec4(pos_new_uv * 2.0 - 1.0, 0.0, 1.0);
}
"""

_MASK_FRAG = """
void main()
{
    FragColor = vec4(flag, 0.0, 0.0, 1.0);
}
"""

_DILATE_VERT = """
void main()
{
    gl_Position = vec4(pos * 2.0 - 1.0, 0.0, 1.0);
}
"""

# One iteration of the flood. A covered texel passes through untouched; an uncovered
# one takes the mean of whichever of its eight neighbours are covered.
_DILATE_FRAG = """
void main()
{
    ivec2 here = ivec2(gl_FragCoord.xy);
    vec4 texel = texelFetch(src_tex, here, 0);
    if (texel.a > 0.0) {
        FragColor = texel;
        return;
    }
    vec3 total = vec3(0.0);
    float hits = 0.0;
    for (int dy = -1; dy <= 1; dy++) {
        for (int dx = -1; dx <= 1; dx++) {
            if (dx == 0 && dy == 0) continue;
            vec4 neighbour = texelFetch(src_tex, (here + ivec2(dx, dy) + size) % size, 0);
            if (neighbour.a > 0.0) {
                total += neighbour.rgb;
                hits += 1.0;
            }
        }
    }
    FragColor = hits > 0.0 ? vec4(total / hits, 1.0) : vec4(0.0);
}
"""

_LEGACY_BLIT_VERT = """
in vec2 pos_new_uv;
in vec2 uv_old_in;
out vec2 uv_old;
void main()
{
    uv_old = uv_old_in;
    gl_Position = vec4(pos_new_uv * 2.0 - 1.0, 0.0, 1.0);
}
"""

_LEGACY_BLIT_FRAG = """
in vec2 uv_old;
out vec4 FragColor;
uniform sampler2D src_tex;
void main()
{
    FragColor = vec4(texture(src_tex, uv_old).rgb, 1.0);
}
"""

_VECTOR_VERT = """
void main()
{
    value = value_in;
    aux = aux_in;
    gl_Position = vec4(pos_new_uv * 2.0 - 1.0, 0.0, 1.0);
}
"""

_VECTOR_FRAG = """
void main()
{
    FragColor = vec4(value, aux);
}
"""

_LEGACY_VECTOR_VERT = """
in vec2 pos_new_uv;
in vec3 value_in;
in float aux_in;
out vec3 value;
out float aux;
void main()
{
    value = value_in;
    aux = aux_in;
    gl_Position = vec4(pos_new_uv * 2.0 - 1.0, 0.0, 1.0);
}
"""

_LEGACY_VECTOR_FRAG = """
in vec3 value;
in float aux;
out vec4 FragColor;
void main()
{
    FragColor = vec4(value, aux);
}
"""

_LEGACY_MASK_VERT = """
in vec2 pos_new_uv;
in float flag_in;
out float flag;
void main()
{
    flag = flag_in;
    gl_Position = vec4(pos_new_uv * 2.0 - 1.0, 0.0, 1.0);
}
"""

_LEGACY_MASK_FRAG = """
in float flag;
out vec4 FragColor;
void main()
{
    FragColor = vec4(flag, 0.0, 0.0, 1.0);
}
"""


def _legacy_shader(label, vertex_source, fragment_source, original):
    """Pre-CreateInfo GLSL path, kept only as a safety net.

    Blender 5.x expects create_from_info. If that fails the real error is the one
    worth reading, so never let a missing legacy constructor mask it.
    """
    print(f"[sinter] {label} shader: create_from_info failed ({original})")
    try:
        return gpu.types.GPUShader(vertex_source, fragment_source)
    except Exception as exc:
        raise SinterError(
            f"could not build the {label} shader on this build "
            f"(create_from_info: {original}; GLSL fallback: {exc})"
        ) from original


def _blit_shader():
    try:
        iface = gpu.types.GPUStageInterfaceInfo("sinter_blit_iface")
        iface.smooth('VEC2', "uv_old")
        info = gpu.types.GPUShaderCreateInfo()
        info.sampler(0, 'FLOAT_2D', "src_tex")
        info.vertex_in(0, 'VEC2', "pos_new_uv")
        info.vertex_in(1, 'VEC2', "uv_old_in")
        info.vertex_out(iface)
        info.fragment_out(0, 'VEC4', "FragColor")
        info.vertex_source(_BLIT_VERT)
        info.fragment_source(_BLIT_FRAG)
        return gpu.shader.create_from_info(info)
    except Exception as exc:
        return _legacy_shader("blit", _LEGACY_BLIT_VERT, _LEGACY_BLIT_FRAG, exc)


def _mask_shader():
    try:
        iface = gpu.types.GPUStageInterfaceInfo("sinter_mask_iface")
        iface.smooth('FLOAT', "flag")
        info = gpu.types.GPUShaderCreateInfo()
        info.vertex_in(0, 'VEC2', "pos_new_uv")
        info.vertex_in(1, 'FLOAT', "flag_in")
        info.vertex_out(iface)
        info.fragment_out(0, 'VEC4', "FragColor")
        info.vertex_source(_MASK_VERT)
        info.fragment_source(_MASK_FRAG)
        return gpu.shader.create_from_info(info)
    except Exception as exc:
        return _legacy_shader("mask", _LEGACY_MASK_VERT, _LEGACY_MASK_FRAG, exc)


def _vector_shader():
    """Interpolate a vec3 plus one scalar. Carries world normals, tangents, and the
    bitangent sign, which is why the spare channel exists at all."""
    try:
        iface = gpu.types.GPUStageInterfaceInfo("sinter_vector_iface")
        iface.smooth('VEC3', "value")
        iface.smooth('FLOAT', "aux")
        info = gpu.types.GPUShaderCreateInfo()
        info.vertex_in(0, 'VEC2', "pos_new_uv")
        info.vertex_in(1, 'VEC3', "value_in")
        info.vertex_in(2, 'FLOAT', "aux_in")
        info.vertex_out(iface)
        info.fragment_out(0, 'VEC4', "FragColor")
        info.vertex_source(_VECTOR_VERT)
        info.fragment_source(_VECTOR_FRAG)
        return gpu.shader.create_from_info(info)
    except Exception as exc:
        return _legacy_shader("vector", _LEGACY_VECTOR_VERT, _LEGACY_VECTOR_FRAG, exc)


def _dilate_shader():
    """No legacy GLSL twin: this one is new, and 5.0 is the floor the manifest sets."""
    info = gpu.types.GPUShaderCreateInfo()
    info.sampler(0, 'FLOAT_2D', "src_tex")
    info.push_constant('IVEC2', "size")
    info.vertex_in(0, 'VEC2', "pos")
    info.fragment_out(0, 'VEC4', "FragColor")
    info.vertex_source(_DILATE_VERT)
    info.fragment_source(_DILATE_FRAG)
    return gpu.shader.create_from_info(info)


def _offscreen(size):
    try:
        return gpu.types.GPUOffScreen(size, size, format='RGBA16F')
    except TypeError:
        return gpu.types.GPUOffScreen(size, size)


# ----------------------------------------------------------------------------
# source data
# ----------------------------------------------------------------------------

def material_images(obj):
    """Material slot index -> bpy Image. Prefers whatever feeds Base Color."""
    found = {}
    for index, slot in enumerate(obj.material_slots):
        material = slot.material
        if not material or not material.use_nodes:
            continue
        picked = None
        for node in material.node_tree.nodes:
            if node.type != 'BSDF_PRINCIPLED':
                continue
            links = node.inputs["Base Color"].links
            if links:
                source = links[0].from_node
                if source.type == 'TEX_IMAGE' and source.image:
                    picked = source.image
                    break
        if picked is None:
            picked = next(
                (n.image for n in material.node_tree.nodes
                 if n.type == 'TEX_IMAGE' and n.image),
                None,
            )
        if picked is not None:
            found[index] = picked
    return found


def _uv_array(mesh, name):
    """Flat float32 array of a UV layer, two floats per face corner.

    UVs are generic FLOAT2 corner attributes since 3.5. Read them through the
    attribute API first and only fall back to the older uv_layers.data wrapper,
    which is the part most likely to move.
    """
    attr = mesh.attributes.get(name)
    if attr is not None and attr.domain == 'CORNER' and attr.data_type == 'FLOAT2':
        values = np.empty(len(attr.data) * 2, dtype=np.float32)
        attr.data.foreach_get("vector", values)
        return values

    layer = mesh.uv_layers.get(name)
    if layer is None:
        raise SinterError(f"UV layer '{name}' missing")
    values = np.empty(len(layer.data) * 2, dtype=np.float32)
    layer.data.foreach_get("uv", values)
    return values


def pull_new_uv(scan, quad, new_uv, mapping='POLYINTERP_NEAREST', want_normals=False):
    """Give every scan triangle corner the new atlas coordinate it lands on.

    This is the reverse of the obvious direction, and it is the whole trick. Pushing
    the scan's UV onto the quad mesh would force the coarse quads to reference a
    fragmented atlas. Pulling the quad's UV onto the scan instead means the seam
    problem lives in the new atlas, which is coarse and ours.

    Returns (corner_new_uv, corner_old_uv, tri_material_index, corner_normal).
    The normals are world space and only computed when asked for; they are the
    high-poly detail a normal bake captures. Scene unchanged.
    """
    old_name = scan.data.uv_layers.active.name if scan.data.uv_layers.active else None
    if old_name is None:
        raise SinterError(f"'{scan.name}' has no UV layer to copy from")
    if old_name == new_uv:
        raise SinterError(f"source UV layer is already called '{new_uv}'; rename one")

    stale = scan.data.uv_layers.get(new_uv)
    if stale is not None:
        scan.data.uv_layers.remove(stale)
    scan.data.uv_layers.new(name=new_uv)

    mod = scan.modifiers.new("sinter_uv_pull", 'DATA_TRANSFER')
    # Adding a UV layer steals the active slot; put it back on the way out.
    mod.object = quad
    mod.use_loop_data = True
    mod.data_types_loops = {'UV'}
    mod.loop_mapping = mapping
    mod.layers_uv_select_src = 'ALL'
    mod.layers_uv_select_dst = 'NAME'

    eval_obj = None
    try:
        bpy.context.view_layer.update()
        depsgraph = bpy.context.evaluated_depsgraph_get()
        eval_obj = scan.evaluated_get(depsgraph)
        mesh = eval_obj.to_mesh()

        try:
            mesh.calc_loop_triangles()
        except AttributeError:
            pass  # newer builds compute this on access

        for name in (old_name, new_uv):
            if name not in mesh.uv_layers:
                raise SinterError(f"UV layer '{name}' missing after data transfer")

        uv_old = _uv_array(mesh, old_name)
        uv_new = _uv_array(mesh, new_uv)

        tri_count = len(mesh.loop_triangles)
        tri_loops = np.empty(tri_count * 3, dtype=np.int32)
        tri_poly = np.empty(tri_count, dtype=np.int32)
        mesh.loop_triangles.foreach_get("loops", tri_loops)
        mesh.loop_triangles.foreach_get("polygon_index", tri_poly)

        poly_material = np.empty(len(mesh.polygons), dtype=np.int32)
        mesh.polygons.foreach_get("material_index", poly_material)

        corner_new = uv_new.reshape(-1, 2)[tri_loops]
        corner_old = uv_old.reshape(-1, 2)[tri_loops]

        corner_normal = None
        if want_normals:
            _, normal_basis, _ = _world_bases(scan)
            corner_normal = _corner_normals(mesh).reshape(-1, 3)[tri_loops]
            corner_normal, _ = _normalise(corner_normal @ normal_basis.T)

        return corner_new, corner_old, poly_material[tri_poly], corner_normal
    finally:
        if eval_obj is not None:
            try:
                eval_obj.to_mesh_clear()
            except Exception:
                pass
        scan.modifiers.remove(mod)
        stale = scan.data.uv_layers.get(new_uv)
        if stale is not None:
            scan.data.uv_layers.remove(stale)
        restored = scan.data.uv_layers.get(old_name)
        if restored is not None:
            scan.data.uv_layers.active = restored


def reject_straddlers(corner_new, factor):
    """Boolean per-triangle keep mask.

    A scan triangle whose three corners landed in different charts of the new atlas
    spans the gap between them, smearing a streak across the texture. Those triangles
    have a new-UV footprint orders of magnitude larger than their neighbours, so an
    outlier test on the longest UV edge finds them without needing 3D positions.

    They leave a thin band of missing texels along each new seam, which the dilation
    pass then covers.
    """
    tri = corner_new.reshape(-1, 3, 2)
    edges = np.stack(
        [tri[:, 1] - tri[:, 0], tri[:, 2] - tri[:, 1], tri[:, 0] - tri[:, 2]], axis=1
    )
    longest = np.sqrt((edges ** 2).sum(axis=2)).max(axis=1)
    typical = float(np.median(longest))
    if typical <= 0.0:
        return np.ones(len(tri), dtype=bool)
    return longest <= factor * typical


def quad_invented_corners(quad, new_uv):
    """Per-corner (new_uv, invented flag) for the quad mesh itself.

    Used to paint invented regions explicitly rather than letting dilation drag
    neighbouring texture into geometry the scan never saw.
    """
    mesh = quad.data
    attr = mesh.attributes.get(INVENTED_ATTR)
    if attr is None or new_uv not in mesh.uv_layers:
        return None, None

    try:
        mesh.calc_loop_triangles()
    except AttributeError:
        pass

    flags = np.empty(len(mesh.vertices), dtype=bool)
    attr.data.foreach_get("value", flags)

    uv = _uv_array(mesh, new_uv)

    loop_vert = np.empty(len(mesh.loops), dtype=np.int32)
    mesh.loops.foreach_get("vertex_index", loop_vert)

    tri_count = len(mesh.loop_triangles)
    tri_loops = np.empty(tri_count * 3, dtype=np.int32)
    mesh.loop_triangles.foreach_get("loops", tri_loops)

    corner_uv = uv.reshape(-1, 2)[tri_loops]
    corner_flag = flags[loop_vert[tri_loops]].astype(np.float32)
    return corner_uv, corner_flag


# ----------------------------------------------------------------------------
# raster
# ----------------------------------------------------------------------------

def rasterize(corner_new, corner_old, tri_material, images, size):
    """One draw per source texture page, accumulated into one buffer.

    Multi-page is not an optimisation, it is the workaround for the per-shader
    sampler limit: photogrammetry exports routinely carry more texture pages than a
    single shader can bind.
    """
    shader = _blit_shader()
    offscreen = _offscreen(size)
    skipped = 0
    drawn_pages = 0

    try:
        with offscreen.bind():
            framebuffer = gpu.state.active_framebuffer_get()
            framebuffer.clear(color=(0.0, 0.0, 0.0, 0.0))
            gpu.state.blend_set('NONE')
            gpu.state.depth_test_set('NONE')
            gpu.state.face_culling_set('NONE')
            shader.bind()

            for material_index in np.unique(tri_material):
                image = images.get(int(material_index))
                if image is None:
                    skipped += int((tri_material == material_index).sum())
                    continue

                corners = np.repeat(tri_material == material_index, 3)
                positions = corner_new[corners]
                sources = corner_old[corners]

                texture = gpu.texture.from_image(image)
                shader.uniform_sampler("src_tex", texture)
                batch_for_shader(
                    shader, 'TRIS',
                    {"pos_new_uv": positions, "uv_old_in": sources},
                ).draw(shader)
                drawn_pages += 1
                print(f"[sinter] page mat[{material_index}] -> '{image.name}' "
                      f"({len(positions) // 3:,} tris, {image.size[0]}x{image.size[1]})")

                # Photogrammetry pages run to 6382x6382. Held together they were the
                # single largest thing in the process; the draw above is immediate,
                # so each one can go as soon as it has been used.
                del texture, positions, sources

            buffer = framebuffer.read_color(0, 0, size, size, 4, 0, 'FLOAT')
    finally:
        offscreen.free()

    if skipped:
        print(f"[sinter] {skipped:,} triangles skipped: no image on their material")
    if drawn_pages == 0:
        raise SinterError("nothing was drawn; no scan material carried an image texture")

    return np.array(buffer, dtype=np.float32).reshape(-1)


def rasterize_flag(corner_uv, corner_flag, size):
    """Render a per-texel invented mask from the quad mesh."""
    shader = _mask_shader()
    offscreen = _offscreen(size)
    try:
        with offscreen.bind():
            framebuffer = gpu.state.active_framebuffer_get()
            framebuffer.clear(color=(0.0, 0.0, 0.0, 0.0))
            gpu.state.blend_set('NONE')
            gpu.state.depth_test_set('NONE')
            gpu.state.face_culling_set('NONE')
            shader.bind()
            batch_for_shader(
                shader, 'TRIS',
                {"pos_new_uv": corner_uv, "flag_in": corner_flag},
            ).draw(shader)
            buffer = framebuffer.read_color(0, 0, size, size, 4, 0, 'FLOAT')
    finally:
        offscreen.free()
    return np.array(buffer, dtype=np.float32).reshape(-1, 4)[:, 0]


# ----------------------------------------------------------------------------
# normals
# ----------------------------------------------------------------------------

def _normalise(vectors, eps=1e-12):
    """Unit vectors plus a mask of which ones were long enough to trust."""
    length = np.sqrt((vectors ** 2).sum(axis=1))
    good = length > eps
    out = np.zeros_like(vectors)
    out[good] = vectors[good] / length[good][:, None]
    return out, good


def _world_bases(obj):
    """Object-to-world bases: one for directions, one for normals, plus mirror flag.

    Normals need the inverse transpose or non-uniform scale tilts them off the
    surface. A negative determinant flips handedness, which flips the bitangent.
    """
    matrix = obj.matrix_world.to_3x3()
    direction = np.array(matrix, dtype=np.float32)
    normal = np.array(matrix.inverted_safe().transposed(), dtype=np.float32)
    return direction, normal, matrix.determinant() < 0.0


def _corner_normals(mesh):
    """Per-loop normals. MeshLoop.normal went away in 4.1; corner_normals replaced it."""
    count = len(mesh.loops)
    values = np.empty(count * 3, dtype=np.float32)
    corner = getattr(mesh, "corner_normals", None)
    if corner is not None and len(corner) == count:
        corner.foreach_get("vector", values)
        return values
    mesh.loops.foreach_get("normal", values)
    return values


def _tangent_ready(mesh):
    """(mesh, throwaway) — the same mesh, or a triangulated copy if it has n-gons.

    calc_tangents only handles tris and quads. Voxelize and QuadriFlow never produce
    anything else, but a retopo built somewhere else routinely does, and the failure
    lands as 'Tangent space can only be computed for tris/quads' from three stages
    downstream of the mesh that caused it.

    Triangulating a copy is safe because every value taken from it is read per loop
    triangle anyway: same surface, same UVs, more corners.
    """
    totals = np.empty(len(mesh.polygons), dtype=np.int32)
    mesh.polygons.foreach_get("loop_total", totals)
    if len(totals) == 0 or int(totals.max()) <= 4:
        return mesh, None

    import bmesh

    ngons = int((totals > 4).sum())
    print(f"[sinter] {ngons:,} n-gons: triangulating a copy for the tangent frame")
    copy = mesh.copy()
    bm = bmesh.new()
    bm.from_mesh(copy)
    bmesh.ops.triangulate(bm, faces=bm.faces)
    bm.to_mesh(copy)
    bm.free()
    return copy, copy


def quad_tangent_corners(quad, new_uv):
    """Per-corner (new_uv, tangent, bitangent sign, normal) for the quad mesh.

    This is the low-poly frame the baked detail is expressed against. Returned in
    world space, because the scan normals arrive in world space and nothing promises
    the scan and the result object still share a transform by the time a repack-only
    pass runs.

    Four Nones if the mesh carries no such UV layer.
    """
    if new_uv not in quad.data.uv_layers:
        return None, None, None, None

    mesh, throwaway = _tangent_ready(quad.data)
    try:
        return _tangent_corners(quad, mesh, new_uv)
    finally:
        if throwaway is not None:
            bpy.data.meshes.remove(throwaway)


def _tangent_corners(quad, mesh, new_uv):
    try:
        mesh.calc_tangents(uvmap=new_uv)
    except Exception as exc:
        raise SinterError(
            f"could not build a tangent frame from '{new_uv}': {exc}"
        ) from exc

    loops = len(mesh.loops)
    tangent = np.empty(loops * 3, dtype=np.float32)
    sign = np.empty(loops, dtype=np.float32)
    mesh.loops.foreach_get("tangent", tangent)
    mesh.loops.foreach_get("bitangent_sign", sign)
    normal = _corner_normals(mesh)

    try:
        mesh.calc_loop_triangles()
    except AttributeError:
        pass

    tri_loops = np.empty(len(mesh.loop_triangles) * 3, dtype=np.int32)
    mesh.loop_triangles.foreach_get("loops", tri_loops)

    corner_uv = _uv_array(mesh, new_uv).reshape(-1, 2)[tri_loops]
    tangent = tangent.reshape(-1, 3)[tri_loops]
    normal = normal.reshape(-1, 3)[tri_loops]
    sign = sign[tri_loops]

    direction, normal_basis, mirrored = _world_bases(quad)
    tangent, _ = _normalise(tangent @ direction.T)
    normal, _ = _normalise(normal @ normal_basis.T)
    if mirrored:
        sign = -sign

    return corner_uv, tangent, sign, normal


def to_tangent_space(high, tangent, bitangent_sign, low):
    """Express high-poly world normals in the low-poly tangent frame.

    OpenGL green convention: +Y runs along the bitangent, which is what Blender's
    Normal Map node reads. Getting this backwards produces a map that looks entirely
    plausible and lights inside out, so it is pinned by test rather than by eye.

    Texels whose frame is degenerate encode flat. A tangent parallel to the normal
    carries no orientation, and guessing one would bake a lie into the map.

    Returns float32 (N, 3) already encoded to 0..1.
    """
    high = np.asarray(high, dtype=np.float32).reshape(-1, 3)
    tangent = np.asarray(tangent, dtype=np.float32).reshape(-1, 3)
    low = np.asarray(low, dtype=np.float32).reshape(-1, 3)
    sign = np.asarray(bitangent_sign, dtype=np.float32).reshape(-1)

    normal, normal_ok = _normalise(low)
    detail, detail_ok = _normalise(high)

    # calc_tangents does not promise a tangent perpendicular to the normal, and
    # interpolating across a triangle destroys any orthogonality it did have.
    tangent, _ = _normalise(tangent)
    tangent, tangent_ok = _normalise(
        tangent - normal * (normal * tangent).sum(axis=1)[:, None]
    )

    handedness = np.where(sign < 0.0, -1.0, 1.0).astype(np.float32)
    bitangent = np.cross(normal, tangent) * handedness[:, None]

    local = np.stack(
        [
            (detail * tangent).sum(axis=1),
            (detail * bitangent).sum(axis=1),
            (detail * normal).sum(axis=1),
        ],
        axis=1,
    )
    local, local_ok = _normalise(local)

    usable = normal_ok & detail_ok & tangent_ok & local_ok
    local[~usable] = (0.0, 0.0, 1.0)
    return (local * 0.5 + 0.5).astype(np.float32)


def rasterize_vectors(corner_uv, corner_value, corner_aux, size):
    """Draw triangles into the atlas carrying a vec3 and a scalar per corner.

    Returns (size*size, 4) float32: RGB is the interpolated vector, A the scalar.
    Callers pass 1.0 as the scalar when all they want from it is a coverage mask.
    """
    shader = _vector_shader()
    offscreen = _offscreen(size)
    try:
        with offscreen.bind():
            framebuffer = gpu.state.active_framebuffer_get()
            framebuffer.clear(color=(0.0, 0.0, 0.0, 0.0))
            gpu.state.blend_set('NONE')
            gpu.state.depth_test_set('NONE')
            gpu.state.face_culling_set('NONE')
            shader.bind()
            batch_for_shader(
                shader, 'TRIS',
                {
                    "pos_new_uv": corner_uv,
                    "value_in": corner_value,
                    "aux_in": corner_aux,
                },
            ).draw(shader)
            buffer = framebuffer.read_color(0, 0, size, size, 4, 0, 'FLOAT')
    finally:
        offscreen.free()
    return np.array(buffer, dtype=np.float32).reshape(-1, 4)


def bake_normal_map(quad, new_uv, corner_new, corner_normal, size, settings):
    """Tangent-space normal map: high-poly detail in the low-poly frame.

    Three raster passes rather than a ray cast. The scan's own triangles are drawn at
    their new atlas position carrying their world normals, exactly as the colour blit
    draws them carrying their UVs, so the detail lands wherever that triangle ended
    up. Two more passes lay down the quad mesh's tangent frame over the same atlas.
    The per-texel conversion is then plain arithmetic.

    Peak memory is three float32 RGBA readbacks at atlas resolution. At 8K that is
    roughly 3 GB, which is why the caller warns.

    Returns (rgba, covered_fraction) with rgba already encoded and dilated.
    """
    corner_low_uv, tangent, sign, low_normal = quad_tangent_corners(quad, new_uv)
    if corner_low_uv is None:
        raise SinterError(
            f"'{quad.name}' has no '{new_uv}' layer, so there is no frame to bake into"
        )

    ones = np.ones(len(corner_new), dtype=np.float32)
    high = rasterize_vectors(corner_new, corner_normal, ones, size)

    low_ones = np.ones(len(corner_low_uv), dtype=np.float32)
    frame_t = rasterize_vectors(corner_low_uv, tangent, sign, size)
    frame_n = rasterize_vectors(corner_low_uv, low_normal, low_ones, size)

    covered = (high[:, 3] > 0.0) & (frame_n[:, 3] > 0.0)

    rgba = np.empty((size * size, 4), dtype=np.float32)
    rgba[:, :3] = (0.5, 0.5, 1.0)
    rgba[:, 3] = covered

    # Covered texels only, a chunk at a time. Both halves of that matter at 8K: the
    # uncovered ones were being encoded and then overwritten as flat anyway, and
    # to_tangent_space builds a dozen temporaries the shape of its input, which at
    # full atlas size is 800 MB each and enough to put the machine into swap.
    lit = np.flatnonzero(covered)
    step = 4 << 20
    for start in range(0, len(lit), step):
        block = lit[start:start + step]
        rgba[block, :3] = to_tangent_space(
            high[block, :3], frame_t[block, :3], frame_t[block, 3], frame_n[block, :3]
        )
    del lit

    # Three atlas-sized readbacks, ~800 MB at 4K. Nothing below needs them, and
    # dilation is about to allocate again.
    del high, frame_t, frame_n

    rgba = dilate(rgba.reshape(-1), size, settings.dilate_px).reshape(-1, 4)

    # Anything dilation could not reach, and anything the scan never saw, is flat.
    # A normal map has a correct answer for "no data", unlike a colour map.
    still_empty = rgba[:, 3] <= 0.0
    rgba[still_empty, :3] = (0.5, 0.5, 1.0)
    rgba[:, 3] = 1.0

    return rgba.reshape(-1), float(covered.mean())


def dilate(rgba, size, iterations):
    """Flood covered texels outward so mip filtering cannot sample the background.

    On the GPU, because this is the one pass whose cost is per-texel rather than per
    triangle. The numpy version rolled the whole atlas eight times per iteration:
    62s and ~6 GB of churn for one 4K pass, run twice when a normal map is baked,
    which is what pushed a 16 GB machine into swap at 8K and froze Blender.

    Texel lookups wrap at the atlas border, matching the np.roll version it replaced.
    Harmless in practice because charts do not sit flush against the edge once
    island_margin is non-zero.
    """
    if iterations <= 0:
        return rgba

    shader = _dilate_shader()
    # ponytail: three RGBA16F atlases live at once, 1.6 GB of VRAM at 8K. Fine on a
    # discrete card; chunk into tiles if someone runs 8K on shared memory.
    source = gpu.types.GPUTexture(
        (size, size), format='RGBA16F',
        data=gpu.types.Buffer('FLOAT', size * size * 4, rgba),
    )
    textures = (
        gpu.types.GPUTexture((size, size), format='RGBA16F'),
        gpu.types.GPUTexture((size, size), format='RGBA16F'),
    )
    framebuffers = tuple(
        gpu.types.GPUFrameBuffer(color_slots=(texture,)) for texture in textures
    )
    quad = batch_for_shader(shader, 'TRI_FAN', {"pos": ((0, 0), (1, 0), (1, 1), (0, 1))})

    # First pass reads the upload, every pass after it reads what the other slot
    # last held. Only the final result is read back: one transfer, not one per pass.
    current, slot = source, 0
    for _ in range(iterations):
        with framebuffers[slot].bind():
            gpu.state.blend_set('NONE')
            gpu.state.depth_test_set('NONE')
            shader.bind()
            shader.uniform_sampler("src_tex", current)
            shader.uniform_int("size", (size, size))
            quad.draw(shader)
        current, slot = textures[slot], 1 - slot

    buffer = framebuffers[1 - slot].read_color(0, 0, size, size, 4, 0, 'FLOAT')
    return np.asarray(buffer, dtype=np.float32).reshape(-1)


def write_image(rgba, name, size, save_path="", colorspace=None):
    image = bpy.data.images.get(name)
    if image is not None and tuple(image.size) != (size, size):
        bpy.data.images.remove(image)
        image = None
    if image is None:
        image = bpy.data.images.new(name, size, size, alpha=True, float_buffer=True)
    if colorspace is not None:
        # Must precede the write. Assigning a colorspace invalidates the buffer, so
        # setting it afterwards reads back as solid black.
        image.colorspace_settings.name = colorspace
    image.pixels.foreach_set(rgba)
    image.update()

    if save_path:
        image.filepath_raw = bpy.path.abspath(save_path)
        image.file_format = 'OPEN_EXR' if save_path.lower().endswith(".exr") else 'PNG'
        image.save()
        print(f"[sinter] saved {image.filepath_raw}")
    elif image.packed_file is not None:
        # Saving a .blend packs a generated image once, and from then on the packed
        # bytes are what gets written — a second repack updates the buffer, marks the
        # image dirty, and is then silently discarded on save. Measured: 96% coverage
        # in memory, 18% after reload. Re-pack from the buffer we just wrote.
        image.pack()
    return image


# ----------------------------------------------------------------------------

def _normal_path(save_path):
    """Sit the normal map next to the colour one rather than overwriting it."""
    if not save_path:
        return ""
    stem, dot, extension = save_path.rpartition(".")
    if not dot:
        return f"{save_path}_normal"
    return f"{stem}_normal.{extension}"


def repack(scan, quad, new_uv, settings):
    """Full repack. Returns (image, stats dict)."""
    size = int(settings.out_size)
    if size >= 8192:
        print("[sinter] 8K readback allocates ~1GB of float32; expect a pause")

    images = material_images(scan)
    if not images:
        raise SinterError(f"no image textures found on '{scan.name}' materials")

    bake_normal = bool(getattr(settings, "bake_normal", False))
    if bake_normal and size >= 8192:
        print("[sinter] 8K normal bake holds ~3GB of readback; expect a longer pause")

    corner_new, corner_old, tri_material, corner_normal = pull_new_uv(
        scan, quad, new_uv, want_normals=bake_normal
    )
    total_tris = len(tri_material)

    keep = reject_straddlers(corner_new, settings.straddle_factor)
    rejected = int((~keep).sum())
    if rejected:
        corner_mask = np.repeat(keep, 3)
        corner_new = corner_new[corner_mask]
        corner_old = corner_old[corner_mask]
        tri_material = tri_material[keep]
        if corner_normal is not None:
            corner_normal = corner_normal[corner_mask]

    rgba = rasterize(corner_new, corner_old, tri_material, images, size)
    covered = rgba.reshape(-1, 4)[:, 3] > 0.0
    coverage = float(covered.mean())

    invented_texels = 0
    if settings.invented_fill == 'FLAT':
        corner_uv, corner_flag = quad_invented_corners(quad, new_uv)
        if corner_uv is not None:
            flag = rasterize_flag(corner_uv, corner_flag, size)
            target = (~covered) & (flag > 0.5)
            invented_texels = int(target.sum())
            if invented_texels:
                pixels = rgba.reshape(-1, 4)
                pixels[target, 0:3] = np.asarray(settings.invented_colour, dtype=np.float32)
                pixels[target, 3] = 1.0

    rgba = dilate(rgba, size, settings.dilate_px)
    image = write_image(rgba, settings.out_image_name, size, settings.save_path)

    normal_image = None
    normal_coverage = 0.0
    if bake_normal:
        normal_rgba, normal_coverage = bake_normal_map(
            quad, new_uv, corner_new, corner_normal, size, settings
        )
        normal_image = write_image(
            normal_rgba,
            f"{settings.out_image_name}_normal",
            size,
            _normal_path(settings.save_path),
            colorspace='Non-Color',
        )
        print(f"[sinter] normals    {normal_coverage * 100:.1f}% coverage "
              f"-> '{normal_image.name}'")

    return image, normal_image, {
        "triangles": total_tris,
        "rejected": rejected,
        "coverage": coverage,
        "invented_texels": invented_texels,
        "pages": len(images),
        "normal_coverage": normal_coverage,
    }
