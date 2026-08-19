# ams2noams

A Python CLI tool that converts multi-color Bambu Studio AMS `.3mf` files into physically assemblable parts for printers without an AMS. Each color region becomes a separate part with cavity/plug geometry that can be printed individually and snapped or glued together.

## What it does

1. **Color separation** — splits a single mesh into one part per extruder/color
2. **Depth-offset cavity/plug** — colored regions become plugs that slide into matching cavities in the body
3. **Connectors** — clearance gaps, snap ridges, and peg/hole connectors at part interfaces
4. **Connected-component splitting** — geometrically disconnected regions within the same color become separate parts
5. **Protrusion detection** — same-color protrusions (e.g. Pikachu tail) are separated via geodesic wavefront analysis
6. **Assembly order** — determines which parts must be assembled before others (topological sort of insertion dependencies)
7. **Semantic naming** — parts are named by position (Body, Back_Protrusion, Ext3_Top_Left) instead of Part_Ext3b
8. **Print orientation** — each part is rotated to minimize overhang area
9. **Wraparound splitting** — colored regions that wrap >180° around the body are split for multi-axis insertion
10. **Build plate splitting** — parts are distributed across plates when they exceed bed size

## Usage

```bash
python ams2noams.py input.3mf -o output.3mf --peg
```

### Options

| Flag | Default | Description |
|------|---------|-------------|
| `-o` | `<input>_noams.3mf` | Output file path |
| `--depth N` | `1.0` | Cavity/plug depth in mm |
| `--clearance N` | `0.15` | Plug-to-cavity clearance gap in mm |
| `--snap N` | `0.15` | Snap ridge interference in mm |
| `--peg` | off | Enable cylinder peg connectors |
| `--peg-radius N` | `1.5` | Peg radius in mm |
| `--peg-length N` | `3.0` | Peg length in mm |
| `--bed-size WxD` | `256x256` | Build plate size in mm |
| `--no-orient` | off | Disable print orientation optimization |
| `--no-cavity` | off | Flat caps only (no cavity/plug geometry) |
| `--no-close` | off | Raw open patches (no closing geometry) |
| `--no-auto-split` | off | Disable protrusion detection |
| `--min-component N` | `50` | Minimum triangle count per component |

## Requirements

- Python 3
- numpy

## Status

| Phase | Description | Status |
|-------|-------------|--------|
| 1 | Color separation | Done |
| 2 | Depth-offset cavity/plug | Done |
| 3 | Connectors & tolerances | Done |
| 4a | Connected-component splitting + protrusion detection | Done |
| 4b–d | Full automation (assembly order, naming, orientation, plates, wraparound) | Done |

See [ARCHITECTURE.md](ARCHITECTURE.md) for detailed specifications.
