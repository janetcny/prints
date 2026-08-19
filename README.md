# ams2noams

A Python CLI tool that converts multi-color Bambu Studio AMS `.3mf` files into physically assemblable parts for printers without an AMS. Each color region becomes a separate part with cavity/plug geometry that can be printed individually and snapped or glued together.

## What it does

1. **Color separation** — splits a single mesh into one part per extruder/color
2. **Depth-offset cavity/plug** — colored regions become plugs that slide into matching cavities in the body
3. **Connected-component splitting** — geometrically disconnected regions within the same color become separate parts

## Usage

```bash
python ams2noams.py input.3mf -o output.3mf
```

### Options

| Flag | Default | Description |
|------|---------|-------------|
| `-o` | `<input>_noams.3mf` | Output file path |
| `--depth N` | `1.0` | Cavity/plug depth in mm |
| `--no-cavity` | off | Flat caps only (no cavity/plug geometry) |
| `--no-close` | off | Raw open patches (no closing geometry) |
| `--min-component N` | `50` | Minimum triangle count per component; smaller regions merge into the largest |

## Requirements

- Python 3
- numpy

## Status

| Phase | Description | Status |
|-------|-------------|--------|
| 1 | Color separation | Done |
| 2 | Depth-offset cavity/plug | Done |
| 3 | Connectors & tolerances | Not started |
| 4a | Connected-component splitting | Done |
| 4b–d | Full automation (assembly order, cut planes, semantic naming) | Not started |

See [ARCHITECTURE.md](ARCHITECTURE.md) for detailed specifications.
