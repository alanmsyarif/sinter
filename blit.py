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


def pull_new_uv(scan, quad, new_uv, mapping='POLYINTERP_NEAREST'):
    """Give every scan triangle corner the new atlas coordinate it lands on.

    This is the reverse of the obvious direction, and it is the whole trick. Pushing
    the scan's UV onto the quad mesh would force the coarse quads to reference a
    fragmented atlas. Pulling the quad's UV onto the scan instead means the seam
    problem lives in the new atlas, which is coarse and ours.

    Returns (corner_new_uv, corner_old_uv, tri_material_index). Scene unchanged.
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
        return corner_new, corner_old, poly_material[tri_poly]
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
    live_textures = []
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
                live_textures.append(texture)
                shader.uniform_sampler("src_tex", texture)
                batch_for_shader(
                    shader, 'TRIS',
                    {"pos_new_uv": positions, "uv_old_in": sources},
                ).draw(shader)
                drawn_pages += 1
                print(f"[sinter] page mat[{material_index}] -> '{image.name}' "
                      f"({len(positions) // 3:,} tris, {image.size[0]}x{image.size[1]})")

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


def dilate(rgba, size, iterations):
    """Flood covered texels outward so mip filtering cannot sample the background.

    np.roll wraps at the atlas border. Harmless in practice because charts do not sit
    flush against the edge once island_margin is non-zero.
    """
    image = rgba.reshape(size, size, 4)
    neighbours = ((-1, 0), (1, 0), (0, -1), (0, 1), (-1, -1), (-1, 1), (1, -1), (1, 1))

    for _ in range(iterations):
        mask = image[..., 3] > 0.0
        if mask.all():
            break
        accumulated = np.zeros((size, size, 3), dtype=np.float32)
        count = np.zeros((size, size), dtype=np.float32)
        for dy, dx in neighbours:
            shifted = np.roll(np.roll(image[..., :3], dy, axis=0), dx, axis=1)
            shifted_mask = np.roll(np.roll(mask, dy, axis=0), dx, axis=1).astype(np.float32)
            accumulated += shifted * shifted_mask[..., None]
            count += shifted_mask
        fill = (~mask) & (count > 0.0)
        image[fill, :3] = accumulated[fill] / count[fill][:, None]
        image[fill, 3] = 1.0

    return image.reshape(-1)


def write_image(rgba, name, size, save_path=""):
    image = bpy.data.images.get(name)
    if image is not None and tuple(image.size) != (size, size):
        bpy.data.images.remove(image)
        image = None
    if image is None:
        image = bpy.data.images.new(name, size, size, alpha=True, float_buffer=True)
    image.pixels.foreach_set(rgba)
    image.update()

    if save_path:
        image.filepath_raw = bpy.path.abspath(save_path)
        image.file_format = 'OPEN_EXR' if save_path.lower().endswith(".exr") else 'PNG'
        image.save()
        print(f"[sinter] saved {image.filepath_raw}")
    return image


# ----------------------------------------------------------------------------

def repack(scan, quad, new_uv, settings):
    """Full repack. Returns (image, stats dict)."""
    size = int(settings.out_size)
    if size >= 8192:
        print("[sinter] 8K readback allocates ~1GB of float32; expect a pause")

    images = material_images(scan)
    if not images:
        raise SinterError(f"no image textures found on '{scan.name}' materials")

    corner_new, corner_old, tri_material = pull_new_uv(scan, quad, new_uv)
    total_tris = len(tri_material)

    keep = reject_straddlers(corner_new, settings.straddle_factor)
    rejected = int((~keep).sum())
    if rejected:
        corner_mask = np.repeat(keep, 3)
        corner_new = corner_new[corner_mask]
        corner_old = corner_old[corner_mask]
        tri_material = tri_material[keep]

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

    return image, {
        "triangles": total_tris,
        "rejected": rejected,
        "coverage": coverage,
        "invented_texels": invented_texels,
        "pages": len(images),
    }
