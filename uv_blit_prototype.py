"""
uv_blit_prototype.py - GPU raster texture repack, no Cycles bake.

PURPOSE
    Answer one question before building the addon: does a raster blit reproduce a
    raw-photogrammetry texture on a coarse quad mesh as well as a Cycles
    selected-to-active bake?

METHOD
    1. Pull the QUAD mesh's new UV onto the SCAN mesh with a Data Transfer modifier
       (evaluated, non-destructive). Every scan triangle then carries two UVs:
         old uv - its native photogrammetry chart coordinate
         new uv - where that triangle lands in the new atlas
    2. Rasterize the SCAN triangles positioned at their NEW uv, with the fragment
       shader sampling the original texture at the interpolated OLD uv.
       Each source triangle blits its own texels, so chart fragmentation in the raw
       atlas is irrelevant: interpolation never crosses an old chart boundary.
    3. Dilate, so mip filtering does not pull background into charts.

    One draw call per source texture page. No ray casting, no cage, no render engine.

USAGE
    Set the config block below, then run in Blender's Text Editor or:
        blender scene.blend --python uv_blit_prototype.py

    SCAN_OBJ must have its photogrammetry UV + image texture material(s).
    QUAD_OBJ must have the new (coarse, few-chart) UV layout already unwrapped.

STATUS
    Unverified against your Blender build. The GPU module's shader-creation API has
    moved between versions, so build_shader() tries the modern path first and falls
    back to a GLSL string shader. Read the console output; every stage prints.
"""

import time

import bpy
import gpu
import numpy as np
from gpu_extras.batch import batch_for_shader

# ----------------------------------------------------------------------------
# CONFIG
# ----------------------------------------------------------------------------

SCAN_OBJ = "scan"          # raw photogrammetry mesh, high poly, has old UV + texture
QUAD_OBJ = "quad"          # coarse quad mesh, already unwrapped
OLD_UV = ""                # "" = use the scan's active UV layer
NEW_UV = "atlas_new"       # UV layer name on QUAD_OBJ; must differ from OLD_UV
OUT_SIZE = 4096            # output atlas resolution, square
OUT_NAME = "repack"        # bpy.data.images name for the result
OUT_PATH = ""              # "" = keep in-memory only; else absolute .png/.exr path
DILATE_PX = 8              # edge padding iterations
LOOP_MAPPING = 'POLYINTERP_NEAREST'   # Data Transfer face-corner mapping

# ----------------------------------------------------------------------------
# SHADERS
# ----------------------------------------------------------------------------

# Position each scan triangle at its NEW uv (mapped to NDC), sample the original
# texture at the interpolated OLD uv. Alpha is forced to 1.0 so it doubles as an
# unambiguous coverage mask for the dilation pass.

VERT_SRC = """
void main()
{
    uv_old = uv_old_in;
    gl_Position = vec4(pos_new_uv * 2.0 - 1.0, 0.0, 1.0);
}
"""

FRAG_SRC = """
void main()
{
    FragColor = vec4(texture(src_tex, uv_old).rgb, 1.0);
}
"""

LEGACY_VERT_SRC = """
in vec2 pos_new_uv;
in vec2 uv_old_in;
out vec2 uv_old;
void main()
{
    uv_old = uv_old_in;
    gl_Position = vec4(pos_new_uv * 2.0 - 1.0, 0.0, 1.0);
}
"""

LEGACY_FRAG_SRC = """
in vec2 uv_old;
out vec4 FragColor;
uniform sampler2D src_tex;
void main()
{
    FragColor = vec4(texture(src_tex, uv_old).rgb, 1.0);
}
"""


def build_shader():
    try:
        iface = gpu.types.GPUStageInterfaceInfo("uv_blit_iface")
        iface.smooth('VEC2', "uv_old")

        info = gpu.types.GPUShaderCreateInfo()
        info.sampler(0, 'FLOAT_2D', "src_tex")
        info.vertex_in(0, 'VEC2', "pos_new_uv")
        info.vertex_in(1, 'VEC2', "uv_old_in")
        info.vertex_out(iface)
        info.fragment_out(0, 'VEC4', "FragColor")
        info.vertex_source(VERT_SRC)
        info.fragment_source(FRAG_SRC)
        return gpu.shader.create_from_info(info)
    except Exception as exc:
        print(f"[blit] create_from_info unavailable ({exc}); using GLSL string shader")
        return gpu.types.GPUShader(LEGACY_VERT_SRC, LEGACY_FRAG_SRC)


# ----------------------------------------------------------------------------
# SOURCE DATA
# ----------------------------------------------------------------------------

def material_images(obj):
    """material slot index -> bpy Image. Prefers the image feeding Base Color."""
    found = {}
    for idx, slot in enumerate(obj.material_slots):
        mat = slot.material
        if not mat or not mat.use_nodes:
            continue
        picked = None
        for node in mat.node_tree.nodes:
            if node.type != 'BSDF_PRINCIPLED':
                continue
            links = node.inputs["Base Color"].links
            if links and links[0].from_node.type == 'TEX_IMAGE' and links[0].from_node.image:
                picked = links[0].from_node.image
                break
        if picked is None:
            picked = next(
                (n.image for n in mat.node_tree.nodes
                 if n.type == 'TEX_IMAGE' and n.image),
                None,
            )
        if picked is not None:
            found[idx] = picked
    return found


def pull_new_uv(scan, quad):
    """Evaluate scan with a Data Transfer modifier so its loops carry the quad's new UV.

    Returns (corner_new_uv, corner_old_uv, tri_material_index) as numpy arrays,
    the first two with one row per triangle corner. Leaves the scene unchanged.
    """
    if NEW_UV in scan.data.uv_layers:
        scan.data.uv_layers.remove(scan.data.uv_layers[NEW_UV])
    scan.data.uv_layers.new(name=NEW_UV)

    mod = scan.modifiers.new("uv_blit_pull", 'DATA_TRANSFER')
    mod.object = quad
    mod.use_loop_data = True
    mod.data_types_loops = {'UV'}
    mod.loop_mapping = LOOP_MAPPING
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

        old_name = OLD_UV or scan.data.uv_layers.active.name
        if old_name == NEW_UV:
            raise RuntimeError("OLD_UV and NEW_UV must be different layer names")
        for name in (old_name, NEW_UV):
            if name not in mesh.uv_layers:
                raise RuntimeError(f"UV layer '{name}' missing on evaluated scan mesh")

        loop_count = len(mesh.loops)
        uv_old = np.empty(loop_count * 2, dtype=np.float32)
        uv_new = np.empty(loop_count * 2, dtype=np.float32)
        mesh.uv_layers[old_name].data.foreach_get("uv", uv_old)
        mesh.uv_layers[NEW_UV].data.foreach_get("uv", uv_new)

        tri_count = len(mesh.loop_triangles)
        tri_loops = np.empty(tri_count * 3, dtype=np.int32)
        tri_poly = np.empty(tri_count, dtype=np.int32)
        mesh.loop_triangles.foreach_get("loops", tri_loops)
        mesh.loop_triangles.foreach_get("polygon_index", tri_poly)

        poly_mat = np.empty(len(mesh.polygons), dtype=np.int32)
        mesh.polygons.foreach_get("material_index", poly_mat)

        corner_old = uv_old.reshape(-1, 2)[tri_loops]
        corner_new = uv_new.reshape(-1, 2)[tri_loops]
        tri_mat = poly_mat[tri_poly]

        print(f"[blit] scan triangles: {tri_count:,}  (source UV layer '{old_name}')")
        return corner_new, corner_old, tri_mat
    finally:
        if eval_obj is not None:
            try:
                eval_obj.to_mesh_clear()
            except Exception:
                pass
        scan.modifiers.remove(mod)


# ----------------------------------------------------------------------------
# RASTER
# ----------------------------------------------------------------------------

def rasterize(corner_new, corner_old, tri_mat, images):
    """One draw per source texture page, accumulated into a single offscreen buffer."""
    shader = build_shader()

    try:
        offscreen = gpu.types.GPUOffScreen(OUT_SIZE, OUT_SIZE, format='RGBA16F')
    except TypeError:
        offscreen = gpu.types.GPUOffScreen(OUT_SIZE, OUT_SIZE)

    page_textures = []   # keep GPUTexture refs alive until after the draws
    skipped = 0

    try:
        with offscreen.bind():
            fb = gpu.state.active_framebuffer_get()
            fb.clear(color=(0.0, 0.0, 0.0, 0.0))
            gpu.state.blend_set('NONE')
            gpu.state.depth_test_set('NONE')
            gpu.state.face_culling_set('NONE')
            shader.bind()

            for mat_index in np.unique(tri_mat):
                image = images.get(int(mat_index))
                if image is None:
                    skipped += int((tri_mat == mat_index).sum())
                    continue

                mask = np.repeat(tri_mat == mat_index, 3)
                pos = corner_new[mask]
                uvo = corner_old[mask]

                tex = gpu.texture.from_image(image)
                page_textures.append(tex)
                shader.uniform_sampler("src_tex", tex)
                batch = batch_for_shader(
                    shader, 'TRIS', {"pos_new_uv": pos, "uv_old_in": uvo}
                )
                batch.draw(shader)
                print(f"[blit] page mat[{mat_index}] -> '{image.name}' "
                      f"({len(pos) // 3:,} tris, {image.size[0]}x{image.size[1]})")

            buf = fb.read_color(0, 0, OUT_SIZE, OUT_SIZE, 4, 0, 'FLOAT')
    finally:
        offscreen.free()

    if skipped:
        print(f"[blit] WARNING: {skipped:,} triangles skipped, no image on their material")

    return np.array(buf, dtype=np.float32).reshape(-1)


def dilate(rgba, size, iterations):
    """Flood covered texels outward so mip filtering cannot sample the background.

    np.roll wraps at the atlas border; harmless for a prototype, fix with an
    explicit padded buffer if it ever shows up in a result.
    """
    img = rgba.reshape(size, size, 4)
    neighbours = ((-1, 0), (1, 0), (0, -1), (0, 1), (-1, -1), (-1, 1), (1, -1), (1, 1))

    for _ in range(iterations):
        mask = img[..., 3] > 0.0
        if mask.all():
            break
        acc = np.zeros((size, size, 3), dtype=np.float32)
        cnt = np.zeros((size, size), dtype=np.float32)
        for dy, dx in neighbours:
            rgb_s = np.roll(np.roll(img[..., :3], dy, axis=0), dx, axis=1)
            m_s = np.roll(np.roll(mask, dy, axis=0), dx, axis=1).astype(np.float32)
            acc += rgb_s * m_s[..., None]
            cnt += m_s
        fill = (~mask) & (cnt > 0.0)
        img[fill, :3] = acc[fill] / cnt[fill][:, None]
        img[fill, 3] = 1.0

    return img.reshape(-1)


def write_image(rgba):
    image = bpy.data.images.get(OUT_NAME)
    if image and tuple(image.size) != (OUT_SIZE, OUT_SIZE):
        bpy.data.images.remove(image)
        image = None
    if image is None:
        image = bpy.data.images.new(
            OUT_NAME, OUT_SIZE, OUT_SIZE, alpha=True, float_buffer=True
        )
    image.pixels.foreach_set(rgba)
    image.update()
    if OUT_PATH:
        image.filepath_raw = OUT_PATH
        image.file_format = 'OPEN_EXR' if OUT_PATH.lower().endswith(".exr") else 'PNG'
        image.save()
        print(f"[blit] saved {OUT_PATH}")
    return image


# ----------------------------------------------------------------------------

def main():
    scan = bpy.data.objects.get(SCAN_OBJ)
    quad = bpy.data.objects.get(QUAD_OBJ)
    if scan is None or quad is None:
        raise RuntimeError(f"need objects '{SCAN_OBJ}' and '{QUAD_OBJ}' in the scene")
    if NEW_UV not in quad.data.uv_layers:
        raise RuntimeError(f"'{QUAD_OBJ}' has no UV layer named '{NEW_UV}'")

    images = material_images(scan)
    if not images:
        raise RuntimeError(f"no image textures found on '{SCAN_OBJ}' materials")

    t0 = time.perf_counter()
    corner_new, corner_old, tri_mat = pull_new_uv(scan, quad)
    t1 = time.perf_counter()
    rgba = rasterize(corner_new, corner_old, tri_mat, images)
    t2 = time.perf_counter()

    coverage = float((rgba.reshape(-1, 4)[:, 3] > 0.0).mean())
    rgba = dilate(rgba, OUT_SIZE, DILATE_PX)
    t3 = time.perf_counter()

    write_image(rgba)

    print(f"[blit] uv pull   {t1 - t0:6.2f}s")
    print(f"[blit] raster    {t2 - t1:6.2f}s")
    print(f"[blit] dilate    {t3 - t2:6.2f}s")
    print(f"[blit] atlas coverage before dilation: {coverage * 100:.1f}%")
    print(f"[blit] result in bpy.data.images['{OUT_NAME}']")


if __name__ == "__main__":
    main()

# ----------------------------------------------------------------------------
# HOW TO JUDGE THE RESULT
#
# 1. Assign the result image to QUAD_OBJ using the NEW_UV layer. Compare against the
#    scan side by side in the viewport at matched exposure.
# 2. Cycles-bake the same pair (scan -> quad, selected to active, Diffuse/Color, cage
#    tuned until artifact-free) and difference the two images. The blit should be at
#    least as sharp: it copies texels rather than ray-sampling through a cage.
# 3. Read the coverage number. Low coverage means the new unwrap wastes atlas space,
#    or Data Transfer failed to place some scan triangles.
# 4. Look specifically at:
#      - new-atlas chart borders (triangles straddling a new seam - stencil per chart
#        is the fix, not implemented here)
#      - regions where the scan had holes; those have no source texels and will show
#        whatever the dilation dragged in. In the real addon these are masked using
#        the shrinkwrap clamp distance.
#      - texel density loss. If the scan's effective density exceeds what OUT_SIZE can
#        hold, raise OUT_SIZE or move to UDIM tiles before concluding the blit is soft.
# ----------------------------------------------------------------------------
