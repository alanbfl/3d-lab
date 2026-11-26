"""Validated, atomic, idempotent .step and .3mf export into LAB3D_DATA_DIR/exports."""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
import zipfile
from dataclasses import asdict, dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any, Iterable, Mapping
from xml.etree import ElementTree

import numpy as np
import trimesh
from build123d import Mesher, export_step

from fleet_ops.gcode_gate import NEPTUNE4PRO_BOUNDS, PrinterBounds

from .validators import (
    DEFAULT_ANGULAR_TOLERANCE_RAD,
    DEFAULT_MESH_TOLERANCE_MM,
    GeometryMetrics,
    ValidationReport,
    validate_mesh,
    validate_part,
)

EXPORTS_SUBDIR = "exports"
MANIFEST_SCHEMA = 1
STEP_MAGIC = b"ISO-10303-21;"
_SAFE_PART_NAME = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_3MF_MODEL = "3D/3dmodel.model"
_3MF_NS = "{http://schemas.microsoft.com/3dmanufacturing/core/2015/02}"


class ExportOutcome(StrEnum):
    EXPORTED = "EXPORTED"
    NO_OP_IDENTICAL = "NO_OP_IDENTICAL"
    DENY = "DENY"


@dataclass(frozen=True)
class ExportReport:
    outcome: ExportOutcome
    part_name: str
    step_path: Path | None
    threemf_path: Path | None
    manifest_path: Path | None
    step_sha256: str | None
    threemf_sha256: str | None
    spec_sha256: str | None
    validation: ValidationReport | None
    reason: str


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 16), b""):
            digest.update(chunk)
    return digest.hexdigest()


def spec_fingerprint(part_name: str, printer_id: str, metrics: GeometryMetrics,
                     spec_metadata: Mapping[str, Any] | None) -> str:
    """SHA-256 over canonical JSON of name, printer, rounded geometry metrics, and spec metadata."""
    payload = {
        "part_name": part_name,
        "printer_id": printer_id,
        "spec": dict(spec_metadata or {}),
        "volume_mm3": round(metrics.volume_mm3, 3),
        "bbox_mm": [round(metrics.bbox_x_mm, 3), round(metrics.bbox_y_mm, 3), round(metrics.bbox_z_mm, 3)],
        "solid_count": metrics.solid_count,
    }
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode("ascii")).hexdigest()


def load_3mf_mesh(path: Path) -> trimesh.Trimesh:
    """Parse every object mesh of a 3MF archive's core model into one merged trimesh."""
    with zipfile.ZipFile(path) as archive:
        root = ElementTree.fromstring(archive.read(_3MF_MODEL))
    vertices: list[tuple[float, float, float]] = []
    faces: list[tuple[int, int, int]] = []
    for mesh in root.iter(f"{_3MF_NS}mesh"):
        offset = len(vertices)
        for vertex in mesh.iter(f"{_3MF_NS}vertex"):
            vertices.append((float(vertex.get("x")), float(vertex.get("y")), float(vertex.get("z"))))
        for tri in mesh.iter(f"{_3MF_NS}triangle"):
            faces.append((offset + int(tri.get("v1")), offset + int(tri.get("v2")), offset + int(tri.get("v3"))))
    result = trimesh.Trimesh(
        vertices=np.array(vertices, dtype=np.float64).reshape(-1, 3),
        faces=np.array(faces, dtype=np.int64).reshape(-1, 3),
        process=True,
    )
    result.merge_vertices()
    return result


def _deny(part_name: str, reason: str, validation: ValidationReport | None = None) -> ExportReport:
    return ExportReport(ExportOutcome.DENY, part_name, None, None, None, None, None, None, validation, reason)


def _resolve_exports_dir(data_dir: str | os.PathLike[str]) -> Path | None:
    data_root = Path(os.path.realpath(data_dir))
    exports = Path(os.path.realpath(data_root / EXPORTS_SUBDIR))
    if exports == data_root or not exports.is_relative_to(data_root):
        return None
    return exports


def _contained(path: Path, exports: Path) -> bool:
    resolved = Path(os.path.realpath(path))
    return resolved.parent == exports


def _read_manifest(path: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(path.read_text(encoding="ascii"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _identical_on_disk(paths: tuple[Path, Path, Path], spec_sha: str) -> bool:
    step_path, threemf_path, manifest_path = paths
    manifest = _read_manifest(manifest_path)
    if manifest is None or manifest.get("spec_sha256") != spec_sha:
        return False
    if not (step_path.is_file() and threemf_path.is_file()):
        return False
    return (manifest.get("step_sha256") == sha256_file(step_path)
            and manifest.get("threemf_sha256") == sha256_file(threemf_path))


def _temp_path(exports: Path, part_name: str, suffix: str) -> Path:
    handle, name = tempfile.mkstemp(dir=exports, prefix=f".{part_name}.", suffix=suffix)
    os.close(handle)
    return Path(name)


def _write_step(shape: Any, target: Path) -> None:
    if not export_step(shape, str(target)) or target.stat().st_size == 0:
        raise OSError("export_step produced no output")
    with open(target, "rb") as handle:
        if not handle.read(len(STEP_MAGIC)) == STEP_MAGIC:
            raise OSError("STEP output lacks ISO-10303-21 header")


def _write_3mf(shape: Any, target: Path, tolerance: float) -> None:
    mesher = Mesher()
    mesher.add_shape(shape, linear_deflection=tolerance, angular_deflection=DEFAULT_ANGULAR_TOLERANCE_RAD)
    mesher.write(str(target))
    findings = validate_mesh(load_3mf_mesh(target))
    if findings:
        raise OSError("3MF verification failed: " + ",".join(f.code for f in findings))


def export_part(
    shape: Any,
    part_name: str,
    data_dir: str | os.PathLike[str],
    bounds: PrinterBounds = NEPTUNE4PRO_BOUNDS,
    spec_metadata: Mapping[str, Any] | None = None,
    min_wall_mm: float = 0.8,
    min_clearance_mm: float = 0.10,
    declared_walls_mm: Iterable[float] = (),
    declared_clearances_mm: Iterable[float] = (),
    overwrite: bool = False,
    mesh_tolerance: float = DEFAULT_MESH_TOLERANCE_MM,
) -> ExportReport:
    """Validate then atomically export; identical re-export is NO_OP, a differing existing set needs overwrite."""
    if not isinstance(part_name, str) or not _SAFE_PART_NAME.match(part_name):
        return _deny(str(part_name), "UNSAFE_PART_NAME")
    validation = validate_part(
        shape, bounds, min_wall_mm, min_clearance_mm,
        tuple(declared_walls_mm), tuple(declared_clearances_mm), mesh_tolerance,
    )
    if not validation.ok:
        return _deny(part_name, "VALIDATION_FAILED:" + ",".join(validation.codes()), validation)
    exports = _resolve_exports_dir(data_dir)
    if exports is None:
        return _deny(part_name, "PATH_OUTSIDE_DATA_DIR", validation)
    paths = (exports / f"{part_name}.step", exports / f"{part_name}.3mf", exports / f"{part_name}.manifest.json")
    if not all(_contained(path, exports) for path in paths):
        return _deny(part_name, "PATH_OUTSIDE_DATA_DIR", validation)
    spec_sha = spec_fingerprint(part_name, bounds.printer_id, validation.metrics, spec_metadata)
    if not overwrite and _identical_on_disk(paths, spec_sha):
        manifest = _read_manifest(paths[2]) or {}
        return ExportReport(ExportOutcome.NO_OP_IDENTICAL, part_name, *paths, manifest.get("step_sha256"),
                            manifest.get("threemf_sha256"), spec_sha, validation, "IDENTICAL_EXPORT_EXISTS")
    if not overwrite and any(path.exists() for path in paths):
        return _deny(part_name, "EXPORT_CONFLICT_EXISTING_FILES", validation)
    temps: list[Path] = []
    try:
        exports.mkdir(parents=True, exist_ok=True)
        temps = [_temp_path(exports, part_name, s) for s in (".step", ".3mf", ".json")]
        _write_step(shape, temps[0])
        _write_3mf(shape, temps[1], mesh_tolerance)
        step_sha, threemf_sha = sha256_file(temps[0]), sha256_file(temps[1])
        manifest = {
            "schema": MANIFEST_SCHEMA, "part_name": part_name, "printer_id": bounds.printer_id,
            "spec_sha256": spec_sha, "step_sha256": step_sha, "threemf_sha256": threemf_sha,
            "spec": dict(spec_metadata or {}), "metrics": asdict(validation.metrics),
        }
        temps[2].write_text(json.dumps(manifest, sort_keys=True, indent=2, default=str) + "\n", encoding="ascii")
        for temp, final in zip(temps, paths):
            os.replace(temp, final)
    except Exception as exc:
        for temp in temps:
            temp.unlink(missing_ok=True)
        return _deny(part_name, f"EXPORT_FAILED:{type(exc).__name__}:{exc}", validation)
    return ExportReport(ExportOutcome.EXPORTED, part_name, *paths, step_sha, threemf_sha,
                        spec_sha, validation, "EXPORTED")
