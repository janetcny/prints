# Geometry pipeline

The main idea is to turn painted surface regions into separately printable candidate parts. The implementation uses constructive offsets rather than a general boolean solid engine.

```text
3MF archive → validate supported scene → parse mesh and paint
    → group by extruder → split components and optional protrusions
    → boundary loops → optional depth walls/caps/connectors
    → topology diagnostics → assembly/orientation/plate heuristics
    → write temporary archive → atomically replace destination
```

## Source map

| Concern | Functions in `ams2noams.py` |
| --- | --- |
| Input | `read_source_model`, `parse_mesh`, `decode_paint_color` |
| Segmentation | `group_by_extruder`, `build_submeshes`, `split_components` |
| Geometric splitting | `cut_mesh_by_plane`, `find_and_separate_protrusions`, `detect_and_split_wraparound` |
| Closure | `find_boundary_loops`, `close_submesh`, `close_with_depth` |
| Diagnostics | `verify_watertight` counts oriented-edge multiplicities |
| Planning | `compute_assembly_order`, `compute_orientations`, `assign_plates` |
| Output | `write_output`, `_write_output`, XML writers |

Vertices retain their source coordinate strings during raw segmentation. Constructed geometry uses floating-point NumPy calculations. Each submesh stores vertices, triangle indices, a face count, and optional normals.

## Boundaries

Parsing supports a deliberately narrow input contract; unsupported transforms and multiple meshes are rejected. Color decoding does not resolve mixed-paint subdivisions. The zero-gap construction idea does not establish fit on an arbitrary mesh: offset directions, taper, smoothing, and differing boundary geometry can create interference.

The topology diagnostic detects missing reverse edges and repeated edges. It is not a solid validator: self-intersection, coincident disconnected surfaces, and degenerate geometric areas require additional checks. Planning uses bounding boxes rather than collision simulation. Plate assignment does not change object placement.

## Verification

The synthetic cube exercises real ZIP/XML parsing, two-color segmentation, offset closure, and serialization. Regression checks also cover malformed CLI inputs, invalid archives, duplicate-face topology, and preservation of existing output on write failure. These tests support a reproducible software demo, not a physical manufacturing claim.

Earlier roadmap prose included completion badges and results from models not supplied in the repository. Those unsupported assertions have been removed from the current documentation. Future readiness work should add a licensed geometric fixture corpus, independent solid checks, slicer-version acceptance, and measured print/fit results before advertising automatic assembly.
