"""Operators. One full-pipeline run, plus a repack-only pass for iterating on texture
settings without paying for voxelization and QuadriFlow again.
"""

import time

import bpy
from bpy.types import Operator

from . import blit, core
from .core import SinterError

NEW_UV = "sinter_uv"

# Stage order. Each name is both the label the status bar shows and the _Run method
# the operator calls for that tick.
_STAGES = (
    "voxelize", "hygiene", "quadriflow",
    "reproject", "unwrap", "repack", "finish",
)


def _resolve_scan(context):
    settings = context.scene.sinter
    scan = settings.scan or context.active_object
    if scan is None or scan.type != 'MESH':
        raise SinterError("pick a mesh object as the scan")
    if not scan.data.uv_layers:
        raise SinterError(f"'{scan.name}' has no UV layer, so there is nothing to repack")
    return scan


class _Run:
    """One pipeline run, split so a modal operator can drive it a stage at a time.

    The only real difference from doing the whole thing in one call is that results
    ride on the instance instead of in locals. Nothing here touches the scan: every
    stage builds up self.quad, so cancelling is just throwing that away.
    """

    def __init__(self, context):
        self.settings = context.scene.sinter
        self.scan = _resolve_scan(context)
        self.clamp = self.settings.clamp_ratio * self.settings.voxel_size
        self.quad = None
        self.image = None
        self.normal_image = None
        self.stats = None
        self.faces = 0
        self.invented = 0
        self.started = time.perf_counter()
        self._marker = self.started
        print(f"[sinter] --- run on '{self.scan.name}' ---")

    # --- stages -------------------------------------------------------------

    def voxelize(self):
        # A retopo built elsewhere replaces the first three stages outright. It arrives
        # with topology someone chose on purpose, so remeshing it, healing it, or
        # running QuadriFlow over it would all be destroying the reason it exists.
        source = self.settings.quad_source
        if source is not None:
            self.quad = core.adopt(source, name=f"{source.name}_sinter")
            core.check_aligned(self.quad, self.scan)
            self.faces = len(self.quad.data.polygons)
            print(f"[sinter] using '{source.name}' as the retopo, "
                  f"{self.faces:,} faces; voxelize, hygiene and quadriflow skipped")
            return
        self._mark()
        self.quad = core.voxelize(
            self.scan, self.settings.voxel_size, self.settings.voxel_adaptivity,
            name=f"{self.scan.name}_quad",
        )
        print(f"[sinter] voxelize   {len(self.quad.data.polygons):,} faces {self._since()}")

    def hygiene(self):
        if self.settings.quad_source is not None:
            return
        self._mark()
        slivers = core.heal_slivers(self.quad, self.settings.voxel_size)
        dropped = core.drop_small_parts(self.quad, self.settings.min_part_ratio)
        if slivers or dropped:
            print(f"[sinter] hygiene    collapsed {slivers:,} sliver faces, "
                  f"dropped {dropped} loose shells {self._since()}")

    def quadriflow(self):
        # Target Faces 0 is the escape hatch for subjects QuadriFlow cannot keep: a
        # uniform quad field shreds anything thinner than about two quads, and on a
        # scanned cephalopod that is the sucker flanges down every arm. Unwrapping the
        # voxel mesh directly keeps them. The price is in the atlas, not the geometry.
        if self.settings.quad_source is not None:
            return
        if self.settings.target_faces <= 0:
            self.faces = len(self.quad.data.polygons)
            print(f"[sinter] quadriflow skipped, keeping {self.faces:,} voxel faces")
            return
        self._mark()
        self.faces = core.quadrangulate(
            self.quad, self.settings.target_faces, self.settings.preserve_sharp,
            self.settings.preserve_boundary, self.settings.quad_seed,
        )
        print(f"[sinter] quadriflow {self.faces:,} faces {self._since()}")

    def reproject(self):
        if not self.settings.reproject:
            return
        self._mark()
        core.reproject_to_scan(self.quad, self.scan, self.clamp)
        self.invented = core.mark_invented(self.quad, self.scan, self.clamp)
        print(f"[sinter] reproject  clamp {self.clamp:.4f}, "
              f"{self.invented:,} invented verts {self._since()}")

    def unwrap(self):
        self._mark()
        # Before the bake, not after: the normal map is written against this mesh's
        # corner normals, so the shading has to be settled first or the map carries
        # the faceting instead of cancelling it.
        core.shade_smooth(self.quad)
        core.unwrap(self.quad, NEW_UV, self.settings.angle_limit,
                    self.settings.island_margin)
        print(f"[sinter] unwrap     {self._since()}")

    def repack(self):
        self._mark()
        self.image, self.normal_image, self.stats = blit.repack(
            self.scan, self.quad, NEW_UV, self.settings
        )
        print(f"[sinter] repack     {self.stats['triangles']:,} scan tris, "
              f"{self.stats['rejected']:,} straddlers rejected, "
              f"{self.stats['coverage'] * 100:.1f}% coverage {self._since()}")

    def finish(self):
        if self.settings.build_material:
            core.build_material(self.quad, self.image, NEW_UV, self.normal_image)
        if self.settings.hide_scan:
            self.scan.hide_set(True)
        self.settings.last_result = self.quad
        bpy.context.view_layer.objects.active = self.quad

    # --- cancellation -------------------------------------------------------

    def abandon(self):
        """Throw away the half-built result.

        The scan is never modified and hide_scan only happens in finish(), so the
        partial quad object is the entire footprint of an interrupted run.
        """
        if self.quad is None:
            return
        mesh = self.quad.data
        bpy.data.objects.remove(self.quad, do_unlink=True)
        if mesh.users == 0:
            bpy.data.meshes.remove(mesh)
        self.quad = None

    def summary(self):
        return (f"{self.faces:,} quads, {self.stats['coverage'] * 100:.0f}% atlas "
                f"coverage, {self.invented:,} invented verts, "
                f"{time.perf_counter() - self.started:.1f}s")

    # --- timing -------------------------------------------------------------

    def _mark(self):
        self._marker = time.perf_counter()

    def _since(self):
        return f"({time.perf_counter() - self._marker:.2f}s)"


class SINTER_OT_run(Operator):
    bl_idname = "sinter.run"
    bl_label = "Sinter: Voxel to Quad"
    bl_description = (
        "Voxelize the scan, quadrangulate it, reproject onto the original surface, "
        "unwrap, and repack the texture without a Cycles bake"
    )
    bl_options = {'REGISTER', 'UNDO'}

    # Class-level, not a scene property: a second run would fight the first over the
    # same object and settings. Kept off the scene on purpose, so a crash cannot leave
    # a saved .blend permanently refusing to run.
    _active = False

    _timer = None
    _run = None
    _index = 0

    @classmethod
    def poll(cls, context):
        if cls._active:
            return False
        settings = getattr(context.scene, "sinter", None)
        if settings is None:
            return False
        candidate = settings.scan or context.active_object
        return candidate is not None and candidate.type == 'MESH'

    # --- blocking path ------------------------------------------------------
    # Scripts, headless runs, anything with no event loop to tick a timer.

    def execute(self, context):
        try:
            run = _Run(context)
            for name in _STAGES:
                getattr(run, name)()
        except SinterError as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        except Exception as exc:  # surface the traceback, do not swallow it
            import traceback
            traceback.print_exc()
            self.report({'ERROR'}, f"{type(exc).__name__}: {exc}")
            return {'CANCELLED'}

        self.report({'INFO'}, run.summary())
        return {'FINISHED'}

    # --- modal path ---------------------------------------------------------
    # One stage per timer tick. Esc lands between stages: the long stages are
    # blocking C calls (QuadriFlow, the Remesh modifier, Smart UV Project) and
    # Python does not get a look in while one of them is running.

    def invoke(self, context, event):
        try:
            self._run = _Run(context)
        except SinterError as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}

        self._index = 0
        SINTER_OT_run._active = True
        settings = context.scene.sinter
        settings.running = True
        settings.running_stage = _STAGES[0]

        wm = context.window_manager
        wm.progress_begin(0, len(_STAGES))
        self._timer = wm.event_timer_add(0.05, window=context.window)
        wm.modal_handler_add(self)
        self._announce(context)
        return {'RUNNING_MODAL'}

    def modal(self, context, event):
        if event.type == 'ESC' and event.value == 'PRESS':
            print("[sinter] cancelled")
            self.report({'WARNING'}, "Sinter: cancelled")
            return self._stop(context, keep=False)

        if event.type != 'TIMER':
            # leave the viewport usable in the gaps between stages
            return {'PASS_THROUGH'}

        try:
            getattr(self._run, _STAGES[self._index])()
        except SinterError as exc:
            self.report({'ERROR'}, str(exc))
            return self._stop(context, keep=False)
        except Exception as exc:
            import traceback
            traceback.print_exc()
            self.report({'ERROR'}, f"{type(exc).__name__}: {exc}")
            return self._stop(context, keep=False)

        self._index += 1
        context.window_manager.progress_update(self._index)

        if self._index >= len(_STAGES):
            self.report({'INFO'}, self._run.summary())
            return self._stop(context, keep=True)

        context.scene.sinter.running_stage = _STAGES[self._index]
        self._announce(context)
        return {'RUNNING_MODAL'}

    def cancel(self, context):
        """Blender pulling the operator out from under us, e.g. on file load."""
        self._stop(context, keep=False)

    def _announce(self, context):
        context.workspace.status_text_set(
            f"Sinter: {_STAGES[self._index]} "
            f"({self._index + 1}/{len(_STAGES)})  -  Esc to cancel"
        )
        for area in context.screen.areas:
            if area.type == 'VIEW_3D':
                area.tag_redraw()

    def _stop(self, context, keep):
        wm = context.window_manager
        if self._timer is not None:
            wm.event_timer_remove(self._timer)
            self._timer = None
        wm.progress_end()
        context.workspace.status_text_set(None)

        SINTER_OT_run._active = False
        settings = context.scene.sinter
        settings.running = False
        settings.running_stage = ""

        if not keep:
            self._run.abandon()
            return {'CANCELLED'}
        return {'FINISHED'}


class SINTER_OT_repack(Operator):
    bl_idname = "sinter.repack"
    bl_label = "Sinter: Repack Texture Only"
    bl_description = (
        "Re-run just the texture repack against the existing result object. Use this "
        "to iterate on atlas size, dilation, and straddle rejection"
    )
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        settings = getattr(context.scene, "sinter", None)
        return settings is not None and settings.last_result is not None

    def execute(self, context):
        settings = context.scene.sinter
        quad = settings.last_result

        try:
            scan = _resolve_scan(context)
            if quad is None:
                raise SinterError("no previous result to repack; run the full pipeline first")
            if NEW_UV not in quad.data.uv_layers:
                raise SinterError(f"'{quad.name}' has no '{NEW_UV}' layer; run the full pipeline")

            core.shade_smooth(quad)   # the bake writes against this mesh's normals
            image, normal_image, stats = blit.repack(scan, quad, NEW_UV, settings)
            if settings.build_material:
                core.build_material(quad, image, NEW_UV, normal_image)

        except SinterError as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        except Exception as exc:
            import traceback
            traceback.print_exc()
            self.report({'ERROR'}, f"{type(exc).__name__}: {exc}")
            return {'CANCELLED'}

        self.report(
            {'INFO'},
            f"{stats['pages']} source pages, {stats['rejected']:,} straddlers rejected, "
            f"{stats['coverage'] * 100:.0f}% coverage",
        )
        return {'FINISHED'}


class SINTER_OT_pick_active(Operator):
    bl_idname = "sinter.pick_active"
    bl_label = "Use Active Object"
    bl_description = "Set the scan to whatever is currently active"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        return context.active_object is not None and context.active_object.type == 'MESH'

    def execute(self, context):
        context.scene.sinter.scan = context.active_object
        return {'FINISHED'}


CLASSES = (SINTER_OT_run, SINTER_OT_repack, SINTER_OT_pick_active)


def register():
    for cls in CLASSES:
        bpy.utils.register_class(cls)


def unregister():
    for cls in reversed(CLASSES):
        bpy.utils.unregister_class(cls)
