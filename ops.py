"""Operators. One full-pipeline run, plus a repack-only pass for iterating on texture
settings without paying for voxelization and QuadriFlow again.
"""

import time

import bpy
from bpy.types import Operator

from . import blit, core
from .core import SinterError

NEW_UV = "sinter_uv"


def _resolve_scan(context):
    settings = context.scene.sinter
    scan = settings.scan or context.active_object
    if scan is None or scan.type != 'MESH':
        raise SinterError("pick a mesh object as the scan")
    if not scan.data.uv_layers:
        raise SinterError(f"'{scan.name}' has no UV layer, so there is nothing to repack")
    return scan


class SINTER_OT_run(Operator):
    bl_idname = "sinter.run"
    bl_label = "Sinter: Voxel to Quad"
    bl_description = (
        "Voxelize the scan, quadrangulate it, reproject onto the original surface, "
        "unwrap, and repack the texture without a Cycles bake"
    )
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        settings = getattr(context.scene, "sinter", None)
        if settings is None:
            return False
        candidate = settings.scan or context.active_object
        return candidate is not None and candidate.type == 'MESH'

    def execute(self, context):
        settings = context.scene.sinter
        started = time.perf_counter()

        try:
            scan = _resolve_scan(context)
            clamp = settings.clamp_ratio * settings.voxel_size

            print(f"[sinter] --- run on '{scan.name}' ---")

            marker = time.perf_counter()
            quad = core.voxelize(
                scan, settings.voxel_size, settings.voxel_adaptivity,
                name=f"{scan.name}_quad",
            )
            print(f"[sinter] voxelize   {len(quad.data.polygons):,} faces "
                  f"({time.perf_counter() - marker:.2f}s)")

            marker = time.perf_counter()
            dropped = core.drop_small_parts(quad, settings.min_part_ratio)
            if dropped:
                print(f"[sinter] hygiene    dropped {dropped} loose shells "
                      f"({time.perf_counter() - marker:.2f}s)")

            marker = time.perf_counter()
            faces = core.quadrangulate(
                quad, settings.target_faces, settings.preserve_sharp,
                settings.preserve_boundary, settings.quad_seed,
            )
            print(f"[sinter] quadriflow {faces:,} faces "
                  f"({time.perf_counter() - marker:.2f}s)")

            invented = 0
            if settings.reproject:
                marker = time.perf_counter()
                core.reproject_to_scan(quad, scan, clamp)
                invented = core.mark_invented(quad, scan, clamp)
                print(f"[sinter] reproject  clamp {clamp:.4f}, {invented:,} invented verts "
                      f"({time.perf_counter() - marker:.2f}s)")

            marker = time.perf_counter()
            core.unwrap(quad, NEW_UV, settings.angle_limit, settings.island_margin)
            print(f"[sinter] unwrap     ({time.perf_counter() - marker:.2f}s)")

            marker = time.perf_counter()
            image, stats = blit.repack(scan, quad, NEW_UV, settings)
            print(f"[sinter] repack     {stats['triangles']:,} scan tris, "
                  f"{stats['rejected']:,} straddlers rejected, "
                  f"{stats['coverage'] * 100:.1f}% coverage "
                  f"({time.perf_counter() - marker:.2f}s)")

            if settings.build_material:
                core.build_material(quad, image, NEW_UV)
            if settings.hide_scan:
                scan.hide_set(True)

            settings.last_result = quad
            context.view_layer.objects.active = quad

        except SinterError as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        except Exception as exc:  # surface the traceback, do not swallow it
            import traceback
            traceback.print_exc()
            self.report({'ERROR'}, f"{type(exc).__name__}: {exc}")
            return {'CANCELLED'}

        elapsed = time.perf_counter() - started
        self.report(
            {'INFO'},
            f"{faces:,} quads, {stats['coverage'] * 100:.0f}% atlas coverage, "
            f"{invented:,} invented verts, {elapsed:.1f}s",
        )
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

            image, stats = blit.repack(scan, quad, NEW_UV, settings)
            if settings.build_material:
                core.build_material(quad, image, NEW_UV)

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
