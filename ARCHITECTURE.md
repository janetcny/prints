# AMS-to-NoAMS 3MF Assembly Tool — Architectural Specification

## Project Goal

A Python 3 CLI tool that converts a multi-color, single-mesh `.3mf` file
(Bambu Studio AMS style) into a set of **physically assemblable parts** that
can be printed in separate colors without an AMS and snapped/glued together.

This is NOT just a color splitter. The end goal is parts that:
1. Separate cleanly by color
2. Can be physically assembled (slide-in, snap-fit, glue)
3. Have connectors for large pieces (pegs/holes with clearance)
4. Don't require the user to manually design cut planes

## Phased Roadmap

The project is built in 4 phases. Each phase produces a working tool that is
useful on its own. Later phases extend — never rewrite — earlier ones.

---

## Phase 1: Color Separation (foundation)

**What it does:** Splits a single AMS mesh into one part per color/extruder.
Output opens in Bambu Studio with each part assigned to its filament.

**What it does NOT do:** No assembly logic. Parts overlap in space. You can't
physically print and assemble Phase 1 output — the body (default color)
still occupies the full volume, and colored parts are just triangle subsets
sitting inside it.

**Why build it:** Every later phase depends on having correctly identified
which triangles belong to which color. This is the data layer.

### Gate Criteria (must ALL pass to proceed to Phase 2)

| # | Criterion | How to verify |
|---|-----------|---------------|
| G1.1 | Output `.3mf` opens in Bambu Studio without errors | Manual: open file, no crash/warnings |
| G1.2 | Every source triangle appears in exactly one output part | Automated: `sum(part_face_counts) == source_face_count` |
| G1.3 | No out-of-bounds vertex indices in any output part | Automated: `max(v1,v2,v3) < len(vertices)` for all tris |
| G1.4 | Each part is assigned to the correct extruder | Manual: colors match in Bambu Studio preview |
| G1.5 | Vertex coordinates are byte-identical to source | Automated: string comparison, no float round-trip |
| G1.6 | Pikachu AMS sample completes in < 30 seconds | Automated: wall-clock timing |

### Boundary limitation (documented, not hidden)

Triangles with multi-color quad-tree subdivision (~0.04% of total) are
assigned to the default extruder as whole triangles. The tool prints a count
of how many boundary triangles were demoted.

---

## Phase 2: Depth-Offset Cavity/Plug Geometry ✅ COMPLETE

**What it does:** Replaces flat centroid caps with depth-offset geometry so
each color region becomes a plug that slides into a matching cavity in the
body. Plug and cavity surfaces match exactly by construction.

**Dependencies:** `numpy` (added to stdlib-only requirement)

**Approach: Shared-Geometry Depth-Offset Construction**

No boolean operations. No trimesh/manifold3d. Both plug and cavity are
constructed from **shared vertices** with opposite winding:

1. Compute area-weighted vertex normals on the **full original mesh** before
   splitting (boundary vertices need both sides' triangles for correct normals)
2. Carry normals through `build_submeshes()` vertex remapping
3. For each boundary loop, offset boundary vertices inward by `depth` mm
   along full-mesh normals, add wall triangles (2 per edge) and centroid-fan
   bottom cap
4. Wall winding follows naturally from reversed boundary half-edges:
   - Body boundary `(a,b)` → walls `(b,a,a_off), (b,a_off,b_off)` → faces INTO cavity
   - Plug boundary `(b,a)` → walls `(a,b,b_off), (a,b_off,a_off)` → faces OUTWARD
   - Same vertices, opposite winding → zero-gap mating surface

**CLI flags:** `--depth N` (default 1.0mm), `--no-cavity` (Phase 1 flat caps),
`--no-close` (raw open patches)

**Results (Pikachu):** 309,246 output triangles (26,448 closing), all 6 parts
watertight, 42/42 gate checks pass.

### Gate Criteria

| # | Criterion | How to verify |
|---|-----------|---------------|
| G2.1 | All parts watertight after depth-offset closing | Automated: 0 unpaired half-edges per part |
| G2.2 | Plug and cavity surfaces use shared vertex positions | By construction: same normals, same offset formula |
| G2.3 | Wall winding correct (no inverted normals) | Automated: half-edge pairing check |
| G2.4 | Already-closed meshes (e.g. Ext 4) unchanged | Automated: 0 closing triangles added |
| G2.5 | `--no-cavity` still produces Phase 1 flat-cap output | Automated: regression test |

### Future Enhancement: Uniform Slide Direction

The current implementation offsets boundary vertices along **per-vertex
normals**. This works well at shallow depth (1mm) but can create undercuts
on highly curved boundaries at larger depths, preventing the piece from
physically sliding in.

Analysis of the Snoopy No-AMS reference model (SNOOPY_p1s.3mf) shows that
its mouth piece uses a **uniform slide direction** (+X, into the head) rather
than per-vertex normals. The back cap normal is [-1.000, -0.007, 0.000],
confirming a single extrusion axis. The plug is a thick solid (~2.2mm mean,
variable depth) rather than a thin-wall offset.

**When to implement:** If users report parts that won't slide in due to
undercuts at curved boundaries, or if `--depth` values > 2mm are needed.

**Possible approaches:**
- **Average boundary normal:** Compute mean normal of all boundary vertices
  in a loop, use as uniform direction. Simple, works for most convex patches.
- **PCA of boundary positions:** First principal component of boundary vertex
  positions gives the dominant axis. Good for elongated regions.
- **User-specified:** `--slide-direction X` (or Y/Z) for manual override.
- **Per-loop automatic:** Each boundary loop gets its own computed direction.
  Different color regions may need different slide directions.

**Planned approach: Adaptive per-loop selection**

Both strategies should coexist. The tool selects per boundary loop (not per
part — a single part can have multiple loops, each closed independently):

1. For each boundary loop, compute the **mean normal** of the loop's boundary
   vertices (from full-mesh normals).
2. Measure the **max angular deviation** of any boundary vertex normal from
   the mean.
3. Decision rule:
   - Deviation < threshold → **uniform direction** (use the mean normal).
     The boundary sits on a roughly consistent surface, so a single slide
     direction is safe and avoids undercuts.
   - Deviation ≥ threshold → **per-vertex normals** (current behavior).
     The boundary wraps around a curve; no single slide direction works
     without self-intersection.
4. The threshold should **scale with depth** — shallow depth tolerates more
   angular spread (e.g. ~45° at 0.5mm, ~20° at 3mm) because the wall
   height is too short for undercuts to matter.
5. A `--slide-mode` CLI flag can override: `auto` (default, adaptive),
   `normal` (always per-vertex), `uniform` (always uniform per-loop mean).

This is a per-loop decision, which is the right granularity — the body's 12
loops each sit on different parts of the surface with different curvatures,
and a cheek loop has very different geometry from a tail loop.

---

## Phase 3: Connectors & Tolerances ✅ COMPLETE

**What it does:** Adds mechanical connectors (peg/hole pairs) at cut
interfaces between body sub-parts and between body and colored insets. Applies
clearance offsets so parts fit together without force or excessive looseness.

**Key operations:**
1. At each cut plane interface, identify flat face pairs between adjacent
   body sub-parts
2. Place cylindrical peg/hole connectors at those interfaces:
   - Peg: cylinder added (boolean union) to one face
   - Hole: slightly larger cylinder subtracted (boolean difference) from
     the mating face
   - Default clearance: 0.15mm radial gap (tunable via `--clearance`)
   - Default peg diameter: 3mm, length: 4mm (tunable)
3. For colored inset parts: add alignment pegs if the cavity is large
4. Chamfer/fillet peg tips for easier insertion (45° lead-in)

### Gate Criteria

| # | Criterion | How to verify |
|---|-----------|---------------|
| G3.1 | Every cut interface has at least one peg/hole pair | Automated: count connectors per interface ≥ 1 |
| G3.2 | Peg and hole are coaxial with correct clearance | Automated: `hole_radius - peg_radius == clearance` |
| G3.3 | Parts assemble without boolean overlap (pegs fit in holes) | Automated: no mesh intersection when parts are placed at nominal position |
| G3.4 | Connectors don't protrude outside the part bounding box | Automated: connector geometry ⊂ part bounding box |
| G3.5 | All parts remain watertight after connector addition | Automated: `trimesh.is_watertight` |
| G3.6 | Physical test print: parts snap together by hand | Manual: print one cut interface, verify fit |

---

## Phase 4: Full Automation & Polish

### Phase 4a: Connected-Component Splitting ✅ COMPLETE

**What it does:** Splits geometrically disconnected regions within the same
extruder into separate output parts. Each component gets its own boundary
loops, closing geometry, and assembly interfaces.

**Approach:** Union-find on shared vertices within each extruder's submesh.
Two triangles are in the same component if they share at least one vertex.
Components below `--min-component` triangles (default 50) are merged back
into the largest component to filter boundary artifacts.

**Results:**
- Pikachu: 6 extruder groups → 13 separate parts (Ext 2 ×2, Ext 3 ×5,
  Ext 4 ×2, Ext 5 ×2)
- EVE: 3 extruder groups → 4 parts (Ext 3 ×2; 20 tiny artifacts merged)
- Corgi: 4 extruder groups → 9 parts

**ID scheme change:** Parts are now keyed by `(extruder, component_index)`
tuples. Part and wrapper IDs are assigned sequentially across all parts.
Multiple components from the same extruder share the extruder assignment
but get distinct names (Part_Ext3a, Part_Ext3b, etc.).

**Known limitation:** Connected-component splitting only separates regions
with no shared vertices. The Pikachu tail is connected to the body mesh
(same continuous surface), so it remains in a single Ext 1 component.
Separating it would require bottleneck detection and cut-plane generation.

### Phase 4b–d: Full Automation ✅ COMPLETE

**What it does:** Automatically determines assembly order, orients parts
for printing, names parts semantically, handles wraparound regions, and
distributes parts across build plates.

**Key operations (all implemented):**
1. Assembly order DAG — topological sort of insertion dependencies, printed
   to output. Detects when inserting plug A requires passing through plug B.
2. Print orientation — tests 7 candidate rotations per part, selects the one
   minimizing overhang area (triangles with face normal >45° below horizontal).
   Per-part build transforms in the output 3MF.
3. Semantic part naming — position-based names from bounding box analysis
   (Body, Back_Protrusion, Ext3_Top_Left, etc.) instead of Part_Ext3b.
4. Wraparound detection — colored regions spanning >160° of boundary normal
   divergence are split via cut plane through the mesh centroid, using PCA
   to find the splitting axis. Activates the previously unused
   `cut_mesh_by_plane()` function.
5. Build plate splitting — greedy first-fit-decreasing bin packing on XY
   footprints. Linked parts (body-plug pairs) prefer the same plate.
   `--bed-size WxD` flag (default 256x256mm).
6. Bottleneck detection for same-color protrusions (implemented in Phase 4a).

### Gate Criteria

| # | Criterion | How to verify |
|---|-----------|---------------|
| G4.1 | Pikachu AMS converts to assemblable parts with zero user input | Manual: print all parts, assemble, visual quality matches AMS print |
| G4.2 | Snoopy AMS converts to assemblable parts with zero user input | Manual: same as above, different geometry validates generalization |
| G4.3 | No part requires supports on more than 30% of its surface | Automated: overhang analysis per part |
| G4.4 | Assembly order is unambiguous (no circular dependencies) | Automated: assembly graph is a DAG |

---

---

## Phase 1 Detailed Specification

Everything below this line is the Phase 1 spec. Phases 2-4 will get their
own detailed specs when Phase 1 passes its gate criteria.

---

## Affected Touchpoints

### Files Created

| File | Purpose |
|------|---------|
| `ams2noams.py` | The entire tool. Single file, no packages. |

### External Dependencies

**None.** stdlib only: `zipfile`, `xml.etree.ElementTree` (read-only parsing),
`uuid`, `json`, `argparse`, `sys`, `os`, `io`, `collections.defaultdict`.

XML output is written via **string formatting**, not ElementTree serialization.
This avoids namespace prefix mangling (`ns0:` → `p:`).

### Functions (top-down call order)

```
main()
├── parse_args()                    # argparse: input.3mf, -o output.3mf
├── validate_input(zf)              # reject already-split / missing mesh
├── read_source_model(zf)           # find component paths in 3dmodel.model
│   └── returns: mesh_model_path, build_transform, source_metadata_xml
├── parse_mesh(zf, path)            # iterparse the object model file
│   └── returns: vertices[], triangles[], default_extruder
├── decode_paint_color(value)       # paint_color string → extruder int
│   └── returns: (extruder_number, is_boundary_flag)
├── group_by_extruder(triangles)    # dict[extruder] → list of triangle indices
├── build_submeshes(vertices, triangles, groups)
│   └── returns: dict[extruder] → {verts: [], tris: [], face_count: int}
├── split_components(submesh)        # union-find → list of sub-submeshes
│   └── returns: list of submesh dicts (one per connected component)
│       # Merges components below --min-component into largest
├── part_ids(submeshes)              # sequential ID assignment
│   └── returns: dict[(ext,comp)] → (part_id, wrapper_id)
├── part_name(key, submeshes)        # Part_Ext3a / Part_Ext3 naming
├── write_output(input_zf, submeshes, build_transform, args)
│   ├── write_object_models()       # one .model XML per component
│   ├── write_main_model()          # 3D/3dmodel.model with components
│   ├── write_rels()                # 3D/_rels/3dmodel.model.rels (generated)
│   ├── write_model_settings()      # Metadata/model_settings.config
│   ├── write_cut_information()     # Metadata/cut_information.xml
│   └── copy_passthrough_files()    # everything else from source zip
└── print_summary()                 # extruder counts, boundary demotion count
```

---

## Critical Design Decisions

### 1. Memory: `iterparse()` with element clearing

The mesh model file can be 200+ MB. We do NOT hold the full DOM.

```python
for event, elem in ET.iterparse(f, events=('end',)):
    tag = elem.tag.split('}')[-1]
    if tag == 'vertex':
        vertices.append((elem.get('x'), elem.get('y'), elem.get('z')))
        elem.clear()
    elif tag == 'triangle':
        triangles.append({
            'v1': int(elem.get('v1')),
            'v2': int(elem.get('v2')),
            'v3': int(elem.get('v3')),
            'ext': decode_paint_color(elem.get('paint_color'))[0]
        })
        elem.clear()
```

Vertices are stored as **string tuples** `(x_str, y_str, z_str)` — never
converted to float. This preserves the source file's exact decimal
representation and avoids floating-point round-trip precision loss.

Each triangle is stored as a **4-int tuple** `(v1, v2, v3, extruder)` — 4
machine ints, not a dict. For 2M triangles this is ~64 MB (vs ~800 MB for DOM).

### 2. XML output: string templates, not ElementTree

ElementTree mangles namespace prefixes on serialization. Our output XML is
simple and repetitive, so we write it with f-strings and a helper that
XML-escapes attribute values.

Namespace declarations are written verbatim to match the reference file:

```xml
<model unit="millimeter" xml:lang="en-US"
  xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02"
  xmlns:BambuStudio="http://schemas.bambulab.com/package/2021"
  xmlns:p="http://schemas.microsoft.com/3dmanufacturing/production/2015/06"
  requiredextensions="p">
```

### 3. paint_color decoding

**Simple values** (uniform whole-triangle color) are decoded by formula:

| Hex string | Decimal | Extruder | Formula |
|------------|---------|----------|---------|
| *(absent)* | — | default | from model_settings |
| `4` | 4 | 1 | `val // 4` for val ≤ 8 |
| `8` | 8 | 2 | `val // 4` for val ≤ 8 |
| `0C` | 12 | 3 | `(val - 12) // 16 + 3` for val ≥ 12 |
| `1C` | 28 | 4 | ″ |
| `2C` | 44 | 5 | ″ |
| `3C` | 60 | 6 | ″ |
| `4C` | 76 | 7 | ″ (predicted, untested) |

Confirmed empirically:
- `8` → ext 2 (SNOOPY cross-ref, 100% of `8`-tagged parts = ext 2)
- `0C` → ext 3 (SNOOPY cross-ref)
- `1C` → ext 4 (Pikachu count exact match: 24,576 = 24,576)
- `4` → ext 1 (count residual: NONE + `4` + boundary = No-AMS ext 1)

```python
def decode_paint_color(value, default_extruder=1):
    if value is None:
        return (default_extruder, False)
    val = int(value, 16)
    if val <= 8:
        return (val // 4, False)      # 4→1, 8→2
    if val >= 12 and val % 16 == 12:
        return ((val - 12) // 16 + 3, False)  # 0C→3, 1C→4, ...
    # Anything else is a boundary triangle (long subdivision string)
    return (default_extruder, True)
```

**Boundary triangles** (long hex strings that don't match the simple pattern)
are assigned to `default_extruder`. The function returns `is_boundary=True`
so the caller can count and report them.

### 4. ID numbering scheme

Each extruder group `N` (1-based) gets a deterministic ID pair:

- **Object model file:** `3D/Objects/object_{N*2-1}.model`
- **Object ID inside that file:** `N*2 - 1` (the "part ID")
- **Wrapper object ID in main model:** `N*2` (the "component wrapper ID")
- **UUIDs:** generated fresh with `uuid.uuid4()`

Example for 6 extruders:

| Ext | File | Part obj ID | Wrapper obj ID |
|-----|------|-------------|----------------|
| 1 | object_1.model | 1 | 2 |
| 2 | object_3.model | 3 | 4 |
| 3 | object_5.model | 5 | 6 |
| 4 | object_7.model | 7 | 8 |
| 5 | object_9.model | 9 | 10 |
| 6 | object_11.model | 11 | 12 |

### 5. Transform handling

- **Component-level transforms:** identity (`1 0 0 0 1 0 0 0 1 0 0 0`).
  All parts share the source mesh's coordinate space.
- **Build-item transforms:** the source AMS file's single `<item>` transform
  is copied **verbatim** to **every** build item in the output. This places
  all parts at the same position/scale on the build plate.

### 6. Input validation

`validate_input()` checks:

1. The archive contains `3D/3dmodel.model` — abort if missing.
2. The main model has exactly **one** `<item>` in `<build>` — abort with
   "multi-object input not supported" if more than one.
3. The referenced object model file exists and contains a `<mesh>` element
   with `<vertices>` and `<triangles>` — abort if missing.
4. At least one triangle has a `paint_color` attribute — warn (but proceed)
   if none found (output will be a single-part copy).

---

## Output File Structure

### Files generated from scratch

| Path | Generated by |
|------|-------------|
| `3D/3dmodel.model` | `write_main_model()` |
| `3D/Objects/object_{N}.model` (one per extruder) | `write_object_models()` |
| `3D/_rels/3dmodel.model.rels` | `write_rels()` |
| `Metadata/model_settings.config` | `write_model_settings()` |
| `Metadata/cut_information.xml` | `write_cut_information()` |
| `Metadata/filament_sequence.json` | `write_filament_sequence()` |

### Files copied verbatim from source

| Path | Reason safe to copy |
|------|-------------------|
| `[Content_Types].xml` | Uses `<Default Extension="model">`, covers all `.model` files |
| `_rels/.rels` | Points to `3D/3dmodel.model` (unchanged path) + thumbnails |
| `Metadata/project_settings.config` | Slicer settings, not object-dependent |
| `Metadata/slice_info.config` | Client version header only |
| `Auxiliaries/**` | Thumbnails and images, no object references |

### Files NOT copied (stale, would reference wrong IDs)

| Path | Reason dropped |
|------|---------------|
| `3D/Objects/object_*.model` (source) | Replaced by new per-extruder files |
| Source `3D/_rels/3dmodel.model.rels` | Replaced by generated version |
| Source `Metadata/model_settings.config` | Replaced by generated version |
| Source `Metadata/cut_information.xml` | Replaced by generated version |
| Source `Metadata/filament_sequence.json` | Replaced by generated version |

---

## XML Templates

### Per-extruder object model (`3D/Objects/object_{N}.model`)

```xml
<?xml version="1.0" encoding="UTF-8"?>
<model unit="millimeter" xml:lang="en-US"
  xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02"
  xmlns:BambuStudio="http://schemas.bambulab.com/package/2021"
  xmlns:p="http://schemas.microsoft.com/3dmanufacturing/production/2015/06"
  requiredextensions="p">
 <metadata name="BambuStudio:3mfVersion">1</metadata>
 <resources>
  <object id="{part_id}" p:UUID="{uuid}" type="model">
   <mesh>
    <vertices>
     <vertex x="{x}" y="{y}" z="{z}"/>
     ...
    </vertices>
    <triangles>
     <triangle v1="{v1}" v2="{v2}" v3="{v3}"/>
     ...
    </triangles>
   </mesh>
  </object>
 </resources>
 <build/>
</model>
```

No `paint_color` attribute on output triangles. Clean single-color parts.

### Main model (`3D/3dmodel.model`)

```xml
<?xml version="1.0" encoding="UTF-8"?>
<model unit="millimeter" xml:lang="en-US"
  xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02"
  xmlns:BambuStudio="http://schemas.bambulab.com/package/2021"
  xmlns:p="http://schemas.microsoft.com/3dmanufacturing/production/2015/06"
  requiredextensions="p">
 {metadata_elements_from_source}
 <resources>
  {for each extruder group:}
  <object id="{wrapper_id}" p:UUID="{uuid}" type="model">
   <components>
    <component p:path="/3D/Objects/object_{file_N}.model"
      objectid="{part_id}" p:UUID="{uuid}"
      transform="1 0 0 0 1 0 0 0 1 0 0 0"/>
   </components>
  </object>
 </resources>
 <build p:UUID="{uuid}">
  {for each extruder group:}
  <item objectid="{wrapper_id}" p:UUID="{uuid}"
    transform="{source_build_transform}" printable="1"/>
 </build>
</model>
```

### Relationships (`3D/_rels/3dmodel.model.rels`)

```xml
<?xml version="1.0" encoding="UTF-8"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
 {for i, each extruder group:}
 <Relationship Target="/3D/Objects/object_{file_N}.model" Id="rel-{i}"
   Type="http://schemas.microsoft.com/3dmanufacturing/2013/01/3dmodel"/>
</Relationships>
```

### Model settings (`Metadata/model_settings.config`)

```xml
<?xml version="1.0" encoding="UTF-8"?>
<config>
  {for each extruder group:}
  <object id="{wrapper_id}">
    <metadata key="name" value="Part_Ext{N}"/>
    <metadata key="extruder" value="{N}"/>
    <metadata face_count="{triangle_count}"/>
    <part id="{part_id}" subtype="normal_part">
      <metadata key="name" value="Part_Ext{N}"/>
      <metadata key="matrix" value="1 0 0 0 0 1 0 0 0 0 1 0 0 0 0 1"/>
      <metadata key="source_object_id" value="0"/>
      <metadata key="source_volume_id" value="0"/>
      <metadata key="source_offset_x" value="0"/>
      <metadata key="source_offset_y" value="0"/>
      <metadata key="source_offset_z" value="0"/>
      <mesh_stat face_count="{triangle_count}" edges_fixed="0"
        degenerate_facets="0" facets_removed="0"
        facets_reversed="0" backwards_edges="0"/>
    </part>
  </object>
  <plate>
    <metadata key="plater_id" value="1"/>
    <metadata key="plater_name" value=""/>
    <metadata key="locked" value="false"/>
    {for each extruder group:}
    <model_instance>
      <metadata key="object_id" value="{wrapper_id}"/>
      <metadata key="instance_id" value="0"/>
      <metadata key="identify_id" value="{wrapper_id}"/>
    </model_instance>
  </plate>
</config>
```

### Cut information (`Metadata/cut_information.xml`)

```xml
<?xml version="1.0" encoding="utf-8"?>
<objects>
 {for each extruder group:}
 <object id="{part_id}">
  <cut_id id="0" check_sum="1" connectors_cnt="0"/>
 </object>
</objects>
```

### Filament sequence (`Metadata/filament_sequence.json`)

```json
{"plate_1":{"nozzle_sequence":[],"optimal_assignment":[],"sequence":[]}}
```

---

## Definition of Done

### Structural Correctness

- [ ] Output `.3mf` is a valid ZIP archive that Bambu Studio opens without
      import errors or crash.
- [ ] Every triangle from the source mesh appears in exactly one output part.
      `sum(face_count for all parts) == source triangle count`.
- [ ] No vertex index in any output `<triangle>` exceeds the vertex count of
      its containing `<vertices>` block.
- [ ] Vertex coordinate strings in the output are byte-identical to the source
      (no float round-trip: stored and written as strings).
- [ ] Each output object model file is well-formed XML with correct namespace
      declarations (`xmlns`, `xmlns:p`, `xmlns:BambuStudio`).
- [ ] `3D/_rels/3dmodel.model.rels` contains exactly one `<Relationship>`
      entry per output object model file. No stale references to source files.
- [ ] `Metadata/model_settings.config` assigns the correct `extruder` value
      to each part (matching the paint_color decoding).

### Slicer Compatibility

- [ ] Bambu Studio import: all parts visible, each assigned to the correct
      filament slot, positioned identically to the source AMS model on the
      build plate.
- [ ] No "missing file" or "broken reference" warnings on import.
- [ ] Namespace prefixes are exactly `p:` and `BambuStudio:` — not `ns0:`,
      not full URI inline.

### paint_color Decoding

- [ ] `decode_paint_color(None)` returns the default extruder.
- [ ] `decode_paint_color("4")` → 1, `("8")` → 2, `("0C")` → 3,
      `("1C")` → 4, `("2C")` → 5, `("3C")` → 6.
- [ ] Any value not matching the simple formula returns
      `(default_extruder, is_boundary=True)`.
- [ ] The tool prints to stderr: `"N boundary triangles assigned to default
      extruder (color boundary approximation)"`.

### Memory & Performance

- [ ] Mesh parsing uses `iterparse()` with `elem.clear()`. The full DOM tree
      is never held in memory.
- [ ] Vertices stored as string tuples, triangles as int tuples. No
      intermediate Python dicts per element.
- [ ] The Pikachu AMS sample (282K tris, 25 MB) completes in under 30 seconds.

### Input Validation

- [ ] Rejects archives with no `3D/3dmodel.model` (clear error message).
- [ ] Rejects multi-object / multi-item AMS files (clear error message
      suggesting the file may already be split).
- [ ] Warns (does not abort) if no `paint_color` attributes found.
- [ ] Rejects files where the referenced object model is missing from the ZIP.

### CLI Interface

- [ ] Usage: `python3 ams2noams.py input.3mf [-o output.3mf]`
- [ ] Default output filename: `{input_stem}_NoAMS.3mf`
- [ ] Exits 0 on success, 1 on error.
- [ ] Summary printed to stdout on success:
      ```
      Created: Pikachu_AMS_NoAMS.3mf
      Parts: 6
        Ext 1: 227,649 triangles (Part_Ext1)
        Ext 2:   3,769 triangles (Part_Ext2)
        ...
      Boundary triangles demoted to default: 123
      ```

### What Phase 1 Does NOT Do (deferred to later phases)

- Does NOT cut the body mesh to enable physical assembly (Phase 2)
- Does NOT add connectors or clearance tolerances (Phase 3)
- Does NOT auto-detect cut planes or name parts semantically (Phase 4)
- Does NOT subdivide boundary triangles (quad-tree geometry splitting)
- Does NOT handle multi-object AMS files (multiple meshes on one plate)
- Does NOT handle `pid`/`p1` standard 3MF material properties (only
  Bambu's proprietary `paint_color` attribute)
- Does NOT preserve per-object slicer overrides (layer height, infill, etc.)
  from the source `model_settings.config`
