---
paths:
  - 'cad/**/*.py'
  - 'src/cad_engine/**/*.py'
  - 'slicer/**/*.json'
  - 'materials/**/*'
---

# CAD and Materials Rules

- Treat build123d parametric B-Rep as the SSOT for functional parts, fixtures, and printer mods.
- Run CAD dependencies in the isolated Python 3.12 `.venv` managed by `uv`; never in global Python.
- Assert printability automatically: manifold and watertight solid, printer build volume, minimum wall thickness, fastener clearances.
- Write immutable `.step` and `.3mf` exports only to the gitignored `LAB3D_DATA_DIR`; never commit them to Git.
- Reserve Blender for aesthetic or organic geometry and future 3D scan cleanup; join Blender meshes to build123d mechanical interfaces.
- Keep vanilla OrcaSlicer machine, process, and filament JSON profiles in `slicer/`, versioned cleanly with one change per commit.
- Record material tests as structured matrices in `materials/`: flow, Pressure Advance, shrinkage, clearance, adhesion.
- Keep files pure ASCII, LF, under 500 lines.
