"""Sidebar panel, 3D View > N > Sinter."""

import bpy
from bpy.types import Panel


class _SinterPanel:
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = "Sinter"


class SINTER_PT_main(_SinterPanel, Panel):
    bl_label = "Sinter"

    def draw(self, context):
        layout = self.layout
        settings = context.scene.sinter

        row = layout.row(align=True)
        row.prop(settings, "scan", text="")
        row.operator("sinter.pick_active", text="", icon='EYEDROPPER')
        layout.prop(settings, "quad_source", text="Retopo")
        if settings.quad_source is not None:
            layout.label(text="Starts at reproject", icon='INFO')

        layout.separator()
        if settings.running:
            # The button is drawn regardless; poll() greys it out for the real run.
            # This flag only drives the label, so a stale one costs nothing.
            box = layout.box()
            box.label(text=f"{settings.running_stage}...", icon='SORTTIME')
            box.label(text="Esc to cancel")
        layout.operator("sinter.run", icon='MOD_REMESH')

        if settings.last_result is not None:
            box = layout.box()
            box.label(text=settings.last_result.name, icon='OUTLINER_OB_MESH')
            box.operator("sinter.repack", icon='TEXTURE')


class SINTER_PT_voxel(_SinterPanel, Panel):
    bl_label = "Voxelize"
    bl_parent_id = "SINTER_PT_main"

    def draw(self, context):
        layout = self.layout
        layout.use_property_split = True
        settings = context.scene.sinter

        layout.prop(settings, "voxel_size")
        layout.prop(settings, "voxel_adaptivity")
        layout.prop(settings, "min_part_ratio")


class SINTER_PT_quad(_SinterPanel, Panel):
    bl_label = "Quadrangulate"
    bl_parent_id = "SINTER_PT_main"

    def draw(self, context):
        layout = self.layout
        layout.use_property_split = True
        settings = context.scene.sinter

        layout.prop(settings, "target_faces")
        layout.prop(settings, "preserve_sharp")
        layout.prop(settings, "preserve_boundary")
        layout.prop(settings, "quad_seed")


class SINTER_PT_reproject(_SinterPanel, Panel):
    bl_label = "Reproject"
    bl_parent_id = "SINTER_PT_main"

    def draw_header(self, context):
        self.layout.prop(context.scene.sinter, "reproject", text="")

    def draw(self, context):
        layout = self.layout
        layout.use_property_split = True
        settings = context.scene.sinter
        layout.active = settings.reproject

        layout.prop(settings, "clamp_ratio")
        clamp = settings.clamp_ratio * settings.voxel_size
        layout.label(text=f"Clamp distance: {clamp:.4f}", icon='DRIVER_DISTANCE')


class SINTER_PT_unwrap(_SinterPanel, Panel):
    bl_label = "Unwrap"
    bl_parent_id = "SINTER_PT_main"
    bl_options = {'DEFAULT_CLOSED'}

    def draw(self, context):
        layout = self.layout
        layout.use_property_split = True
        settings = context.scene.sinter

        layout.prop(settings, "angle_limit")
        layout.prop(settings, "island_margin")


class SINTER_PT_repack(_SinterPanel, Panel):
    bl_label = "Repack Texture"
    bl_parent_id = "SINTER_PT_main"

    def draw(self, context):
        layout = self.layout
        layout.use_property_split = True
        settings = context.scene.sinter

        layout.prop(settings, "out_size")
        layout.prop(settings, "dilate_px")
        layout.prop(settings, "straddle_factor")

        layout.separator()
        layout.prop(settings, "invented_fill")
        if settings.invented_fill == 'FLAT':
            layout.prop(settings, "invented_colour")

        layout.separator()
        layout.prop(settings, "bake_normal")

        layout.separator()
        layout.prop(settings, "out_image_name")
        layout.prop(settings, "save_path")


class SINTER_PT_output(_SinterPanel, Panel):
    bl_label = "Output"
    bl_parent_id = "SINTER_PT_main"
    bl_options = {'DEFAULT_CLOSED'}

    def draw(self, context):
        layout = self.layout
        layout.use_property_split = True
        settings = context.scene.sinter

        layout.prop(settings, "build_material")
        layout.prop(settings, "hide_scan")


CLASSES = (
    SINTER_PT_main,
    SINTER_PT_voxel,
    SINTER_PT_quad,
    SINTER_PT_reproject,
    SINTER_PT_unwrap,
    SINTER_PT_repack,
    SINTER_PT_output,
)


def register():
    for cls in CLASSES:
        bpy.utils.register_class(cls)


def unregister():
    for cls in reversed(CLASSES):
        bpy.utils.unregister_class(cls)
