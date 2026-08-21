# sinter — repository

Source for the Sinter Blender extension. User-facing documentation lives in
[`sinter/README.md`](sinter/README.md), which ships inside the package; this file covers
working on it.

## Layout

| Path | |
|---|---|
| `sinter/` | the extension itself — this directory is what gets zipped |
| `sinter/core.py` | mesh stages: voxelize, hygiene, quadrangulate, reproject, unwrap |
| `sinter/blit.py` | GPU raster: texture repack and the tangent-space normal bake |
| `sinter/ops.py` | operators, stage decomposition, modal progress and cancellation |
| `tests/` | run under Blender, not pytest |
| `uv_blit_prototype.py` | standalone prototype that predates the addon |

## Tests

Blender bundles its own Python, and the code imports `bpy`, `bmesh` and `gpu`, so the
suites run inside Blender rather than through pytest. From the repository root:

```
blender -b --factory-startup --python tests/test_normals.py
blender -b --factory-startup --python tests/test_stages.py
```

Each prints one line per test and exits non-zero on failure.

`tests/test_stages.py` needs the mushroom scan at
`cc0-mushroom/source/YAMAGATA017-W15-1all.gltf`, and takes a few minutes because it runs
QuadriFlow for real.

**What the suites cannot reach:** background Blender has no GPU context and no window
manager loop, so the raster passes, the modal operator, and Esc handling are not covered.
Those need a windowed Blender and, for Esc, a human.

## Building the package

```
python -c "import zipfile, pathlib; root = pathlib.Path('sinter'); out = pathlib.Path('sinter-0.2.0.zip'); z = zipfile.ZipFile(out, 'w', zipfile.ZIP_DEFLATED); [z.write(f, f.as_posix()) for f in sorted(root.rglob('*')) if f.is_file() and '__pycache__' not in f.parts]; z.close()"
```

Version comes from `sinter/blender_manifest.toml`; bump it there and match the zip name.

## Installing a build

```
blender --command extension install-file -r user_default -e sinter-0.2.0.zip
```

Restart Blender afterwards. A running instance can overwrite `userpref.blend` on exit and
undo the enable flag.
