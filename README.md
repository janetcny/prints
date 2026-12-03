# ams2noams

**An experimental geometry pipeline for printing multicolor models with a single-material printer.**

Given a supported Bambu Studio painted `.3mf` mesh, the tool separates color regions and generates candidate cavity/plug geometry. The idea is to print colors separately and assemble them afterward. It is a computational-geometry project, not an AI model or a guarantee that arbitrary models can be assembled.

## Try it with an original sample

Python 3.10+ is required. No printer, API key, or downloaded model is needed for the demo.

```bash
python -m venv .venv
source .venv/bin/activate  # Windows: .venv\Scripts\activate
python -m pip install -e .
python examples/make_demo.py demo/two-color-cube.3mf
ams2noams demo/two-color-cube.3mf -o demo/separated.3mf --no-auto-split --no-orient --no-smooth --no-snap
python -m unittest discover -s tests -v
```

The sample is an original 20 mm cube with a contrasting top face. The converter produces two parts and prints face counts and a proposed assembly order. Open `demo/separated.3mf` in your slicer to inspect the result; arrange the parts before slicing. The automated regression checks archive integrity, face/index validity, and closed edge topology for this fixture. They do not establish physical fit or slicer compatibility across versions.

For color separation alone, without added geometry:

```bash
ams2noams demo/two-color-cube.3mf -o demo/surfaces.3mf --no-close --no-auto-split --no-orient
```

This preserves source triangles as open color patches and is useful for inspecting the segmentation stage, not printing solid parts.

## What the project demonstrates

- **Mesh processing:** paint decoding, color grouping, connected components, and boundary loops.
- **Geometry construction:** normal-based offsets, tapered walls, and optional snap/peg geometry without a boolean-mesh dependency.
- **Heuristic planning:** protrusion detection, insertion-dependency ordering, overhang-based orientation, and suggested plate grouping.
- **Reliable file handling:** explicit input constraints, validated numeric arguments, and atomic output replacement. The source file cannot be overwritten.

The core uses Python and NumPy. See [ARCHITECTURE.md](ARCHITECTURE.md) for the pipeline and its boundaries.

## Input contract and limits

Supported input has one build item, one mesh (inline or one external component), millimeter units, and simple per-triangle Bambu `paint_color` assignments. Build translation is accepted; non-identity build rotation/scale and component transforms are rejected. Multiple mesh objects/components are rejected rather than silently merged. A model with no paint attributes becomes a single-color input.

- Subdivided/mixed paint encodings fall back to the default extruder, with a warning.
- Boundary closure is heuristic. Concave caps, self-intersections, undercuts, clearance, and physical insertion are not fully validated.
- Closed directed-edge topology is necessary but does not prove a valid printable solid. Invalid topology produces a warning; inspect the resulting file.
- Snap features and pegs are experimental. Pegs are appended geometry, not a robust boolean union with the plug.
- Assembly order is a bounding-box heuristic; cycles are reported and broken deterministically.
- Plate grouping is advisory metadata. The tool does not pack parts into nonoverlapping bed coordinates; arrange them in the slicer.
- Orientation is heuristic and may change the assembled preview. Use `--no-orient` to preserve it.
- No physical-print acceptance or broad performance benchmark is claimed. Large archives are processed in memory; use trusted local models.

## Useful options

| Option | Purpose |
| --- | --- |
| `--depth 1.0` | Candidate cavity/plug depth in mm |
| `--clearance 0.15` | Candidate fit gap in mm |
| `--no-snap` | Disable snap ridge |
| `--peg` | Enable experimental cylindrical connectors |
| `--no-smooth` | Preserve boundary vertices |
| `--slide-mode auto\|normal\|uniform` | Select offset direction heuristic |
| `--no-auto-split` | Disable body protrusion splitting |
| `--no-orient` | Preserve original orientation |
| `--bed-size 256x256` | Bed footprint for advisory plate grouping |
| `--no-cavity` | Close with flat centroid caps |
| `--no-close` | Export open color patches |

Run `ams2noams --help` for all parameters. Existing output files are replaced only after a complete archive is written; use a new output name to retain prior results.

## Repository

- `ams2noams.py`: CLI and geometry implementation.
- `examples/make_demo.py`: original sample generator.
- `tests/test_conversion.py`: CLI and geometry regression tests.
- `pyproject.toml`: installable package and dependency declaration.

The example contains no third-party character models. This repository currently makes no open-source license grant; choose a license before distribution for reuse.
