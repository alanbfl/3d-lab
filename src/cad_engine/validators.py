"""Printability validation: B-Rep topology, build volume, mesh manifoldness, walls, clearances."""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Iterable

import numpy as np
import trimesh

from fleet_ops.gcode_gate import NEPTUNE4PRO_BOUNDS, PrinterBounds

SEVERITY_ERROR = "ERROR"
SEVERITY_WARN = "WARN"
DEFAULT_MIN_WALL_MM = 0.8
DEFAULT_MIN_CLEARANCE_MM = 0.10
DEFAULT_MESH_TOLERANCE_MM = 0.05
DEFAULT_ANGULAR_TOLERANCE_RAD = 0.2
_EPS = 1e-9


@dataclass(frozen=True)
class PrintabilityFinding:
    code: str
    severity: str
    message: str


@dataclass(frozen=True)
class GeometryMetrics:
    volume_mm3: float
    bbox_x_mm: float
    bbox_y_mm: float
    bbox_z_mm: float
    solid_count: int
    is_valid_brep: bool
    is_watertight: bool
    is_winding_consistent: bool
    triangle_count: int


@dataclass(frozen=True)
class ValidationReport:
    ok: bool
    printer_id: str
    metrics: GeometryMetrics
    findings: tuple[PrintabilityFinding, ...]

    def codes(self) -> tuple[str, ...]:
        return tuple(finding.code for finding in self.findings)


EMPTY_METRICS = GeometryMetrics(0.0, 0.0, 0.0, 0.0, 0, False, False, False, 0)


def _error(code: str, message: str) -> PrintabilityFinding:
    return PrintabilityFinding(code, SEVERITY_ERROR, message)


def _empty_mesh() -> trimesh.Trimesh:
    return trimesh.Trimesh(vertices=np.zeros((0, 3)), faces=np.zeros((0, 3), dtype=np.int64), process=False)


def _solids(shape: Any) -> list[Any]:
    try:
        return list(shape.solids())
    except Exception:
        return []


def tessellate_to_trimesh(
    shape: Any,
    tolerance: float = DEFAULT_MESH_TOLERANCE_MM,
    angular_tolerance: float = DEFAULT_ANGULAR_TOLERANCE_RAD,
) -> trimesh.Trimesh:
    """Tessellate a build123d Shape into a merged trimesh; empty or degenerate input yields an empty mesh."""
    if shape is None or not _solids(shape):
        return _empty_mesh()
    try:
        vertices, triangles = shape.tessellate(tolerance, angular_tolerance)
    except Exception:
        return _empty_mesh()
    if not vertices or not triangles:
        return _empty_mesh()
    verts = np.array([(v.X, v.Y, v.Z) for v in vertices], dtype=np.float64)
    faces = np.array(triangles, dtype=np.int64)
    mesh = trimesh.Trimesh(vertices=verts, faces=faces, process=True)
    mesh.merge_vertices()
    return mesh


def validate_mesh(mesh: trimesh.Trimesh) -> tuple[PrintabilityFinding, ...]:
    """Check a triangle mesh for emptiness, watertightness, and consistent manifold winding."""
    if mesh is None or len(mesh.faces) == 0:
        return (_error("EMPTY_MESH", "triangle mesh has zero faces"),)
    findings: list[PrintabilityFinding] = []
    if not mesh.is_watertight:
        findings.append(_error("NON_WATERTIGHT_MESH", "mesh has open boundary edges (not watertight)"))
    if not mesh.is_winding_consistent:
        findings.append(_error("NON_MANIFOLD_WINDING", "mesh face winding is inconsistent (non-manifold)"))
    return tuple(findings)


def _brep_is_valid(shape: Any) -> bool:
    try:
        flag = shape.is_valid
        return bool(flag() if callable(flag) else flag)
    except Exception:
        return False


def _bbox(shape: Any) -> tuple[float, float, float]:
    try:
        size = shape.bounding_box().size
        return float(size.X), float(size.Y), float(size.Z)
    except Exception:
        return 0.0, 0.0, 0.0


def _volume(shape: Any) -> float:
    try:
        return float(shape.volume)
    except Exception:
        return 0.0


def _check_bounds(dims: tuple[float, float, float], bounds: PrinterBounds) -> list[PrintabilityFinding]:
    findings: list[PrintabilityFinding] = []
    limits = (bounds.x_max_mm, bounds.y_max_mm, bounds.z_max_mm)
    for axis, size, limit in zip("XYZ", dims, limits):
        if not size > _EPS:
            findings.append(_error("DEGENERATE_BBOX", f"bounding box {axis} size {size:.3f} mm is not positive"))
        elif size > limit + _EPS:
            findings.append(_error(
                "BUILD_VOLUME_EXCEEDED",
                f"bounding box {axis} {size:.3f} mm exceeds {bounds.printer_id} limit {limit:.1f} mm",
            ))
    return findings


def _check_declared(
    values: Iterable[float], minimum: float, code: str, label: str
) -> list[PrintabilityFinding]:
    findings: list[PrintabilityFinding] = []
    for index, raw in enumerate(values):
        value = float(raw)
        if not math.isfinite(value) or value <= 0.0:
            findings.append(_error("INVALID_DECLARATION", f"declared {label}[{index}] {raw!r} is not a positive number"))
        elif value < minimum - _EPS:
            findings.append(_error(code, f"declared {label}[{index}] {value:.3f} mm below minimum {minimum:.3f} mm"))
    return findings


def validate_part(
    shape: Any,
    bounds: PrinterBounds = NEPTUNE4PRO_BOUNDS,
    min_wall_mm: float = DEFAULT_MIN_WALL_MM,
    min_clearance_mm: float = DEFAULT_MIN_CLEARANCE_MM,
    declared_walls_mm: Iterable[float] = (),
    declared_clearances_mm: Iterable[float] = (),
    mesh_tolerance: float = DEFAULT_MESH_TOLERANCE_MM,
) -> ValidationReport:
    """Run every printability check and return a deterministic, ordered report."""
    solids = _solids(shape) if shape is not None else []
    if not solids:
        finding = _error("EMPTY_GEOMETRY", "shape contains no solids")
        return ValidationReport(False, bounds.printer_id, EMPTY_METRICS, (finding,))
    findings: list[PrintabilityFinding] = []
    volume = _volume(shape)
    is_valid_brep = _brep_is_valid(shape)
    if not volume > _EPS:
        findings.append(_error("NON_POSITIVE_VOLUME", f"solid volume {volume:.6f} mm3 is not positive"))
    if not is_valid_brep:
        findings.append(_error("INVALID_BREP", "B-Rep topology check failed"))
    if len(solids) > 1:
        findings.append(PrintabilityFinding(
            "MULTIPLE_SOLIDS", SEVERITY_WARN, f"shape contains {len(solids)} disjoint solids"
        ))
    dims = _bbox(shape)
    findings.extend(_check_bounds(dims, bounds))
    mesh = tessellate_to_trimesh(shape, mesh_tolerance)
    findings.extend(validate_mesh(mesh))
    findings.extend(_check_declared(declared_walls_mm, min_wall_mm, "WALL_TOO_THIN", "wall"))
    findings.extend(_check_declared(
        declared_clearances_mm, min_clearance_mm, "CLEARANCE_TOO_TIGHT", "clearance"
    ))
    metrics = GeometryMetrics(
        volume_mm3=volume,
        bbox_x_mm=dims[0],
        bbox_y_mm=dims[1],
        bbox_z_mm=dims[2],
        solid_count=len(solids),
        is_valid_brep=is_valid_brep,
        is_watertight=bool(len(mesh.faces) and mesh.is_watertight),
        is_winding_consistent=bool(len(mesh.faces) and mesh.is_winding_consistent),
        triangle_count=int(len(mesh.faces)),
    )
    ok = not any(finding.severity == SEVERITY_ERROR for finding in findings)
    return ValidationReport(ok, bounds.printer_id, metrics, tuple(findings))
