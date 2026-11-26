"""CAD engine: build123d printability validation and verified .step/.3mf export."""

from .exporter import (
    ExportOutcome,
    ExportReport,
    export_part,
    load_3mf_mesh,
    sha256_file,
    spec_fingerprint,
)
from .validators import (
    GeometryMetrics,
    PrintabilityFinding,
    ValidationReport,
    tessellate_to_trimesh,
    validate_mesh,
    validate_part,
)

__all__ = [
    "ExportOutcome",
    "ExportReport",
    "GeometryMetrics",
    "PrintabilityFinding",
    "ValidationReport",
    "export_part",
    "load_3mf_mesh",
    "sha256_file",
    "spec_fingerprint",
    "tessellate_to_trimesh",
    "validate_mesh",
    "validate_part",
]
