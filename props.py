"""Scene-level settings for Sinter."""

import bpy
from bpy.props import (
    BoolProperty,
    EnumProperty,
    FloatProperty,
    IntProperty,
    PointerProperty,
    StringProperty,
)
from bpy.types import PropertyGroup


class SinterSettings(PropertyGroup):
    # --- input -------------------------------------------------------------
    scan: PointerProperty(
        name="Scan",
        description="Raw photogrammetry mesh. Left untouched; everything runs on a copy",
        type=bpy.types.Object,
        poll=lambda self, obj: obj.type == 'MESH',
    )
    quad_source: PointerProperty(
        name="Retopo Mesh",
        description=(
            "Use this mesh instead of remeshing the scan. Voxelize, hygiene and "
            "QuadriFlow are skipped and the run starts at reproject, so a retopo built "
            "elsewhere keeps its own topology. Left untouched; the run works on a copy"
        ),
        type=bpy.types.Object,
        poll=lambda self, obj: obj.type == 'MESH',
    )

    # --- voxelize ----------------------------------------------------------
    voxel_size: FloatProperty(
        name="Voxel Size",
        description=(
            "Level set resolution, in scene units. Smaller keeps more shape and costs "
            "more memory. Features thinner than this vanish"
        ),
        default=0.01,
        min=0.00001,
        soft_max=1.0,
        precision=5,
        subtype='DISTANCE',
    )
    voxel_adaptivity: FloatProperty(
        name="Adaptivity",
        description="Reduce voxel output density on flat regions before quadrangulation",
        default=0.0,
        min=0.0,
        max=1.0,
    )
    min_part_ratio: FloatProperty(
        name="Drop Parts Below",
        description=(
            "After voxelization, delete disconnected shells smaller than this fraction "
            "of the largest one. Removes turntable and background junk. 0 disables"
        ),
        default=0.02,
        min=0.0,
        max=1.0,
    )

    # --- quadrangulate -----------------------------------------------------
    target_faces: IntProperty(
        name="Target Faces",
        description=(
            "Quad count requested from QuadriFlow. Set to 0 to skip quadrangulation "
            "entirely and unwrap the voxel mesh as it is: keeps features too thin for "
            "a quad, at the cost of a dense triangle mesh and a badly packed atlas"
        ),
        default=5000,
        min=0,
        soft_max=200000,
    )
    preserve_sharp: BoolProperty(
        name="Preserve Sharp",
        description=(
            "Let QuadriFlow align edge flow to sharp features. Off by default: the "
            "input here is always a voxel level set, whose 'sharp features' are "
            "mostly staircase artifacts. On organic scans it produces faces tens of "
            "times the size of the quads around them. Turn it on for hard-surface "
            "subjects with real creases"
        ),
        default=False,
    )
    preserve_boundary: BoolProperty(
        name="Preserve Boundary",
        description="Keep open mesh boundaries. Rarely useful after voxelization",
        default=False,
    )
    quad_seed: IntProperty(name="Seed", default=0, min=0)

    # --- reproject ---------------------------------------------------------
    reproject: BoolProperty(
        name="Reproject To Scan",
        description=(
            "Pull the quad mesh back onto the original scan surface. Recovers detail "
            "voxelization ate and restores UV correspondence"
        ),
        default=True,
    )
    clamp_ratio: FloatProperty(
        name="Clamp",
        description=(
            "Reprojection distance limit, as a multiple of voxel size. Vertices further "
            "than this from the scan stay on the voxel surface and are marked invented"
        ),
        default=1.5,
        min=0.0,
        soft_max=10.0,
    )

    # --- unwrap ------------------------------------------------------------
    angle_limit: FloatProperty(
        name="Angle Limit",
        description=(
            "Smart UV Project angle limit. HIGHER makes fewer, larger charts. Low "
            "values shatter a voxel-derived quad mesh into thousands of tiny islands"
        ),
        default=1.15192,  # 66 degrees
        min=0.0,
        max=1.5708,
        subtype='ANGLE',
    )
    island_margin: FloatProperty(
        name="Island Margin",
        description="Space between charts in the new atlas",
        default=0.005,
        min=0.0,
        max=0.5,
    )

    # --- repack ------------------------------------------------------------
    out_size: EnumProperty(
        name="Atlas Size",
        description="Resolution of the repacked texture",
        items=[
            ('1024', "1K", ""),
            ('2048', "2K", ""),
            ('4096', "4K", ""),
            ('8192', "8K", ""),
        ],
        default='4096',
    )
    dilate_px: IntProperty(
        name="Dilate",
        description="Edge padding, in pixels. Stops mip filtering pulling background into charts",
        default=8,
        min=0,
        max=64,
    )
    straddle_factor: FloatProperty(
        name="Straddle Reject",
        description=(
            "Drop scan triangles whose new-atlas footprint exceeds this multiple of the "
            "expected size. These are the triangles crossing a new chart seam; dilation "
            "covers the gap they leave. Lower rejects more"
        ),
        default=4.0,
        min=1.0,
        soft_max=50.0,
    )
    invented_fill: EnumProperty(
        name="Invented Regions",
        description=(
            "What to write where voxelization created surface the scan never had, such "
            "as closed holes and bridged gaps"
        ),
        items=[
            ('DILATE', "Dilate", "Let the edge padding flood into them"),
            ('FLAT', "Flat Colour", "Fill with a solid colour so they are obvious"),
        ],
        default='DILATE',
    )
    invented_colour: bpy.props.FloatVectorProperty(
        name="Fill Colour",
        subtype='COLOR',
        size=3,
        default=(1.0, 0.0, 1.0),
        min=0.0,
        max=1.0,
    )
    bake_normal: BoolProperty(
        name="Bake Normal Map",
        description=(
            "Also bake a tangent-space normal map carrying the scan's surface detail. "
            "Uses the same raster as the colour repack, not a Cycles bake. Costs a "
            "second image and roughly three more atlas-sized buffers"
        ),
        default=True,
    )

    out_image_name: StringProperty(
        name="Image Name",
        description="Name of the repacked image datablock",
        default="sinter_atlas",
    )
    save_path: StringProperty(
        name="Save To",
        description="Optional. Write the atlas to disk as well as keeping it in the blend",
        default="",
        subtype='FILE_PATH',
    )

    # --- output ------------------------------------------------------------
    build_material: BoolProperty(
        name="Build Material",
        description="Give the result object a Principled material using the new atlas",
        default=True,
    )
    hide_scan: BoolProperty(
        name="Hide Scan",
        description="Hide the source scan when the run finishes",
        default=True,
    )

    # --- run state ---------------------------------------------------------
    running: BoolProperty(
        name="Running",
        description="A full pipeline run is in progress",
        default=False,
    )
    running_stage: StringProperty(
        name="Stage",
        description="Stage the current run is working on",
        default="",
    )
    last_result: PointerProperty(
        name="Last Result",
        description="Quad object produced by the most recent run",
        type=bpy.types.Object,
    )


def register():
    bpy.utils.register_class(SinterSettings)
    bpy.types.Scene.sinter = PointerProperty(type=SinterSettings)


def unregister():
    del bpy.types.Scene.sinter
    bpy.utils.unregister_class(SinterSettings)
