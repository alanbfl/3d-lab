"""Offline geometry, validation, and export tests for cad_engine, the clearance gauge, and slicer data.

Real build123d 0.13.0 B-Rep solids and real trimesh 4.12.2 meshes; every export lands in tmp_path.

SC-01 HAPPY_PATH: gauge and peg build, validate on both printers, export verified .step/.3mf plus
    manifest; OrcaSlicer profiles and materials/matrix.yaml parse with coherent values.
SC-02 NO_OP: identical re-export returns NO_OP_IDENTICAL without rewriting any file.
SC-03 EDGE_CONFLICT: Neptune 4 Pro vs Centauri Carbon volume split, thin wall, tight clearance,
    path traversal, and conflicting existing exports are denied before any write.
SC-04 FAILURE_RECOVERY: empty geometry, open or mis-wound meshes, invalid specs, and mid-export
    failures leave zero partial files; no binary CAD file is tracked by Git.
"""

from __future__ import annotations

import importlib.util
import json
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest
import trimesh
import yaml
from build123d import Box, Part

from cad_engine import (
    ExportOutcome,
    export_part,
    load_3mf_mesh,
    sha256_file,
    tessellate_to_trimesh,
    validate_mesh,
    validate_part,
)
from cad_engine import exporter as exporter_module
from fleet_ops.gcode_gate import CENTAURI_CARBON_BOUNDS, NEPTUNE4PRO_BOUNDS

ROOT = Path(__file__).resolve().parents[1]


def _load_cad_package():
    spec = importlib.util.spec_from_file_location(
        "cad", ROOT / "cad" / "__init__.py", submodule_search_locations=[str(ROOT / "cad")]
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules["cad"] = module
    spec.loader.exec_module(module)
    return module


_CAD = _load_cad_package()
ClearanceGaugeSpec = _CAD.ClearanceGaugeSpec
build_calibration_set = _CAD.build_calibration_set
build_clearance_gauge = _CAD.build_clearance_gauge

BOTH_PRINTERS = (NEPTUNE4PRO_BOUNDS, CENTAURI_CARBON_BOUNDS)
BINARY_SUFFIXES = (".step", ".stp", ".3mf", ".stl", ".gcode", ".blend", ".db")


@pytest.fixture(scope="module")
def calibration_set():
    return build_calibration_set(ClearanceGaugeSpec())


def _export(part, data_dir: Path, **kwargs):
    return export_part(
        part.shape, part.name, data_dir,
        spec_metadata=part.spec_metadata,
        declared_walls_mm=part.declared_walls_mm,
        declared_clearances_mm=part.declared_clearances_mm,
        **kwargs,
    )


def _files(directory: Path) -> list[str]:
    return sorted(p.name for p in directory.iterdir()) if directory.exists() else []


# SC-01 HAPPY_PATH


@pytest.mark.parametrize("bounds", BOTH_PRINTERS, ids=lambda b: b.printer_id)
def test_sc01_calibration_set_validates_on_both_printers(calibration_set, bounds):
    for part in calibration_set:
        report = validate_part(part.shape, bounds, declared_walls_mm=part.declared_walls_mm,
                               declared_clearances_mm=part.declared_clearances_mm)
        assert report.ok, report.findings
        assert report.findings == ()
        assert report.printer_id == bounds.printer_id
        metrics = report.metrics
        assert metrics.solid_count == 1 and metrics.is_valid_brep
        assert metrics.is_watertight and metrics.is_winding_consistent
        assert metrics.volume_mm3 > 0 and metrics.triangle_count > 0


def test_sc01_gauge_geometry_matches_spec(calibration_set):
    spec = ClearanceGaugeSpec()
    gauge, peg = calibration_set
    assert spec.test_hole_diameters_mm == (6.2, 6.3, 6.4, 6.5, 6.6)
    assert gauge.declared_clearances_mm == spec.clearances_mm
    assert min(gauge.declared_walls_mm) >= spec.min_wall_mm
    size = gauge.shape.bounding_box().size
    assert size.Z == pytest.approx(spec.plate_thickness_mm)
    solid_plate = spec.plate_thickness_mm * size.X * size.Y
    assert gauge.shape.volume < solid_plate
    peg_size = peg.shape.bounding_box().size
    assert peg_size.Z == pytest.approx(spec.flange_height_mm + spec.peg_height_mm)
    assert peg_size.X == pytest.approx(spec.peg_diameter_mm + 2 * spec.flange_width_mm)


def test_sc01_tessellate_to_trimesh_returns_real_closed_mesh():
    mesh = tessellate_to_trimesh(Box(10, 20, 30))
    assert isinstance(mesh, trimesh.Trimesh)
    assert mesh.is_watertight and mesh.is_winding_consistent
    assert mesh.volume == pytest.approx(6000.0, rel=1e-6)
    assert validate_mesh(mesh) == ()


def test_sc01_export_writes_verified_step_3mf_and_manifest(calibration_set, tmp_path):
    data_dir = tmp_path / "data"
    for part in calibration_set:
        report = _export(part, data_dir)
        assert report.outcome is ExportOutcome.EXPORTED, report.reason
        exports = (data_dir / "exports").resolve()
        for path in (report.step_path, report.threemf_path, report.manifest_path):
            assert path.resolve().parent == exports and path.stat().st_size > 0
        assert report.step_path.read_bytes().startswith(b"ISO-10303-21;")
        with zipfile.ZipFile(report.threemf_path) as archive:
            assert archive.testzip() is None
            assert "3D/3dmodel.model" in archive.namelist()
        mesh = load_3mf_mesh(report.threemf_path)
        assert mesh.is_watertight and mesh.is_winding_consistent
        assert mesh.volume == pytest.approx(part.shape.volume, rel=0.02)
        assert sha256_file(report.step_path) == report.step_sha256
        assert sha256_file(report.threemf_path) == report.threemf_sha256
        manifest = json.loads(report.manifest_path.read_text(encoding="ascii"))
        assert manifest["spec_sha256"] == report.spec_sha256
        assert manifest["printer_id"] == NEPTUNE4PRO_BOUNDS.printer_id
        assert manifest["spec"]["part"] == part.name
    assert not [n for n in _files(data_dir / "exports") if n.startswith(".")]


def _load_profile(name: str) -> dict:
    raw = (ROOT / "slicer" / name).read_bytes()
    assert b"\r" not in raw and raw.isascii()
    return json.loads(raw)


@pytest.mark.parametrize("name,bounds", [
    ("neptune4pro_04.json", NEPTUNE4PRO_BOUNDS),
    ("centauri_carbon_04.json", CENTAURI_CARBON_BOUNDS),
], ids=["neptune4pro", "centauri_carbon"])
def test_sc01_slicer_profiles_align_with_bounds(name, bounds):
    profile = _load_profile(name)
    assert profile["printer_id"] == bounds.printer_id
    machine, process = profile["machine"], profile["process"]
    assert machine["type"] == "machine" and process["type"] == "process"
    assert machine["gcode_flavor"] == "klipper"
    x, y = int(bounds.x_max_mm), int(bounds.y_max_mm)
    assert machine["printable_area"] == ["0x0", f"{x}x0", f"{x}x{y}", f"0x{y}"]
    assert float(machine["printable_height"]) == bounds.z_max_mm
    assert float(machine["nozzle_diameter"][0]) == bounds.nozzle_mm
    assert bounds.matches_model(machine["printer_model"])
    assert float(process["layer_height"]) <= 0.75 * bounds.nozzle_mm


def test_sc01_neptune4pro_profile_matches_baseline_audit():
    machine = _load_profile("neptune4pro_04.json")["machine"]
    baseline = (ROOT / "firmware" / "neptune4pro" / "baseline_audit.md").read_text(encoding="ascii")
    assert "max_accel 5000" in baseline and "pressure_advance 0.020" in baseline
    assert machine["machine_max_acceleration_x"] == ["5000"]
    overrides = _load_profile("neptune4pro_04.json")["filament_overrides"]
    assert {k: v["pressure_advance"] for k, v in overrides.items()} == {"PLA": ["0.020"], "PETG": ["0.020"]}


def test_sc01_centauri_carbon_profile_is_corexy_enclosed_hardened():
    profile = _load_profile("centauri_carbon_04.json")
    machine = profile["machine"]
    assert machine["printer_structure"] == "corexy"
    assert machine["enclosed_chamber"] == "1"
    assert machine["nozzle_type"] == "hardened_steel"
    assert set(profile["filament_overrides"]) == {"ABS", "ASA", "PETG-CF", "PA-CF"}


def test_sc01_material_matrix_schema_and_printer_limits():
    raw = (ROOT / "materials" / "matrix.yaml").read_bytes()
    assert b"\r" not in raw and raw.isascii()
    matrix = yaml.safe_load(raw)
    assert matrix["version"] == 1
    printers = matrix["printers"]
    assert set(printers) == {"neptune4pro", "centauri_carbon"}
    for bounds in BOTH_PRINTERS:
        volume = printers[bounds.printer_id]["build_volume_mm"]
        assert volume == [bounds.x_max_mm, bounds.y_max_mm, bounds.z_max_mm]
    materials = {entry["id"]: entry for entry in matrix["materials"]}
    assert set(materials) == {"PLA", "PETG", "ABS", "ASA", "PETG-CF", "PA-CF"}
    test_keys = {"max_volumetric_flow_mm3_s", "pressure_advance", "xy_shrinkage_pct",
                 "clearance_mm", "adhesion_notes", "status"}
    for entry in materials.values():
        assert entry["printers"] and set(entry["printers"]) <= set(printers)
        assert entry["drying"]["temp_c"] > 0 and entry["drying"]["hours"] > 0
        assert entry["build_plate"]
        assert set(entry["tests"]) == test_keys
        assert entry["tests"]["status"] in matrix["statuses"]
        assert entry["tests"]["clearance_mm"] >= 0.10
        for printer_id in entry["printers"]:
            printer = printers[printer_id]
            assert entry["nozzle_c"] <= printer["max_nozzle_c"]
            assert entry["bed_c"] <= printer["max_bed_c"]
            assert entry["chamber_c"] == 0 or printer["enclosed"]
            if entry["id"].endswith("-CF"):
                assert printer["nozzle_type"] == "hardened_steel"


# SC-02 NO_OP


def test_sc02_identical_reexport_is_noop_without_rewrite(calibration_set, tmp_path):
    gauge = calibration_set[0]
    first = _export(gauge, tmp_path / "data")
    assert first.outcome is ExportOutcome.EXPORTED
    paths = (first.step_path, first.threemf_path, first.manifest_path)
    before = {p: (p.stat().st_mtime_ns, p.stat().st_ino, sha256_file(p)) for p in paths}
    listing = _files(tmp_path / "data" / "exports")
    second = _export(gauge, tmp_path / "data")
    assert second.outcome is ExportOutcome.NO_OP_IDENTICAL
    assert second.reason == "IDENTICAL_EXPORT_EXISTS"
    assert second.spec_sha256 == first.spec_sha256
    assert second.step_sha256 == first.step_sha256 and second.threemf_sha256 == first.threemf_sha256
    assert {p: (p.stat().st_mtime_ns, p.stat().st_ino, sha256_file(p)) for p in paths} == before
    assert _files(tmp_path / "data" / "exports") == listing


def test_sc02_overwrite_flag_forces_fresh_export(calibration_set, tmp_path):
    peg = calibration_set[1]
    assert _export(peg, tmp_path / "data").outcome is ExportOutcome.EXPORTED
    again = _export(peg, tmp_path / "data", overwrite=True)
    assert again.outcome is ExportOutcome.EXPORTED
    assert len(_files(tmp_path / "data" / "exports")) == 3


# SC-03 EDGE_CONFLICT


@pytest.mark.parametrize("dims,n4p_ok,cc_ok", [
    ((230.0, 20.0, 10.0), False, True),
    ((20.0, 20.0, 260.0), True, False),
    ((200.0, 200.0, 200.0), True, True),
    ((260.0, 20.0, 10.0), False, False),
], ids=["x230_cc_only", "z260_n4p_only", "fits_both", "fits_neither"])
def test_sc03_build_volume_split_between_printers(dims, n4p_ok, cc_ok):
    solid = Box(*dims)
    for bounds, expected in ((NEPTUNE4PRO_BOUNDS, n4p_ok), (CENTAURI_CARBON_BOUNDS, cc_ok)):
        report = validate_part(solid, bounds)
        assert report.ok is expected
        assert ("BUILD_VOLUME_EXCEEDED" in report.codes()) is (not expected)


def test_sc03_oversized_export_denied_with_zero_files(tmp_path):
    report = export_part(Box(230, 20, 10), "oversized", tmp_path / "data")
    assert report.outcome is ExportOutcome.DENY
    assert report.reason.startswith("VALIDATION_FAILED:") and "BUILD_VOLUME_EXCEEDED" in report.reason
    assert not (tmp_path / "data").exists()


@pytest.mark.parametrize("walls,clearances,code", [
    ((0.79,), (), "WALL_TOO_THIN"),
    ((), (0.05,), "CLEARANCE_TOO_TIGHT"),
    ((0.0,), (), "INVALID_DECLARATION"),
    ((float("nan"),), (), "INVALID_DECLARATION"),
], ids=["thin_wall", "tight_clearance", "zero_wall", "nan_wall"])
def test_sc03_wall_and_clearance_violations_deny_before_export(tmp_path, walls, clearances, code):
    report = export_part(Box(20, 20, 5), "thin_part", tmp_path / "data",
                         declared_walls_mm=walls, declared_clearances_mm=clearances)
    assert report.outcome is ExportOutcome.DENY
    assert code in report.validation.codes()
    assert not (tmp_path / "data").exists()


def test_sc03_thin_gauge_spec_detected_by_declared_walls():
    gauge, _ = build_calibration_set(ClearanceGaugeSpec(min_wall_mm=0.35, bottom_chamfer_mm=0.2))
    report = validate_part(gauge.shape, declared_walls_mm=gauge.declared_walls_mm,
                           declared_clearances_mm=gauge.declared_clearances_mm)
    assert not report.ok and "WALL_TOO_THIN" in report.codes()


@pytest.mark.parametrize("name", ["../evil", "..", "a/b", "a\\b", "", "x.step", "C:evil", " pad"])
def test_sc03_unsafe_part_names_denied(tmp_path, name):
    report = export_part(Box(10, 10, 10), name, tmp_path / "data")
    assert report.outcome is ExportOutcome.DENY and report.reason == "UNSAFE_PART_NAME"
    assert list(tmp_path.iterdir()) == []


def test_sc03_conflicting_existing_export_denied_without_overwrite(calibration_set, tmp_path):
    gauge = calibration_set[0]
    first = _export(gauge, tmp_path / "data")
    before = sha256_file(first.step_path)
    changed = export_part(Box(10, 10, 10), gauge.name, tmp_path / "data")
    assert changed.outcome is ExportOutcome.DENY
    assert changed.reason == "EXPORT_CONFLICT_EXISTING_FILES"
    assert sha256_file(first.step_path) == before


# SC-04 FAILURE_RECOVERY


@pytest.mark.parametrize("shape", [None, Part()], ids=["none", "empty_part"])
def test_sc04_empty_geometry_rejected_and_not_exported(tmp_path, shape):
    report = validate_part(shape)
    assert not report.ok and report.codes() == ("EMPTY_GEOMETRY",)
    assert len(tessellate_to_trimesh(shape).faces) == 0
    exported = export_part(shape, "empty", tmp_path / "data")
    assert exported.outcome is ExportOutcome.DENY
    assert not (tmp_path / "data").exists()


def test_sc04_open_and_miswound_meshes_rejected():
    closed = trimesh.creation.box(extents=(10, 10, 10))
    assert validate_mesh(closed) == ()
    open_mesh = trimesh.Trimesh(vertices=closed.vertices, faces=closed.faces[1:], process=False)
    assert "NON_WATERTIGHT_MESH" in {f.code for f in validate_mesh(open_mesh)}
    flipped_faces = closed.faces.copy()
    flipped_faces[0] = flipped_faces[0][::-1]
    miswound = trimesh.Trimesh(vertices=closed.vertices, faces=flipped_faces, process=False)
    assert "NON_MANIFOLD_WINDING" in {f.code for f in validate_mesh(miswound)}
    empty = trimesh.Trimesh(vertices=closed.vertices[:0], faces=closed.faces[:0], process=False)
    assert [f.code for f in validate_mesh(empty)] == ["EMPTY_MESH"]


@pytest.mark.parametrize("kwargs", [
    {"peg_diameter_mm": 0.0},
    {"plate_thickness_mm": -1.0},
    {"min_wall_mm": float("nan")},
    {"clearances_mm": ()},
    {"clearances_mm": (0.2, 0.1)},
    {"clearances_mm": (0.1, -0.1)},
    {"fastener_holes_mm": (3.2, 0.0)},
    {"peg_height_mm": 5.0},
    {"bottom_chamfer_mm": -0.1},
    {"bottom_chamfer_mm": 3.0},
    {"tip_chamfer_mm": 3.0},
    {"flange_width_mm": True},
], ids=lambda kw: "-".join(f"{k}={v}" for k, v in kw.items()))
def test_sc04_invalid_gauge_spec_raises(kwargs):
    with pytest.raises(ValueError, match="ClearanceGaugeSpec"):
        ClearanceGaugeSpec(**kwargs)


def test_sc04_mid_export_failure_leaves_zero_partial_files(calibration_set, tmp_path, monkeypatch):
    def failing_3mf(shape, target, tolerance):
        target.write_bytes(b"partial")
        raise OSError("simulated 3MF writer failure")

    monkeypatch.setattr(exporter_module, "_write_3mf", failing_3mf)
    gauge = calibration_set[0]
    report = _export(gauge, tmp_path / "data")
    assert report.outcome is ExportOutcome.DENY
    assert report.reason == "EXPORT_FAILED:OSError:simulated 3MF writer failure"
    assert _files(tmp_path / "data" / "exports") == []
    monkeypatch.undo()
    assert _export(gauge, tmp_path / "data").outcome is ExportOutcome.EXPORTED
    assert build_clearance_gauge(ClearanceGaugeSpec()).volume == pytest.approx(gauge.shape.volume)


def test_sc04_no_binary_cad_files_in_git_paths():
    git = shutil.which("git")
    assert git, "git executable required for tracked-path audit"
    listed = subprocess.run([git, "ls-files", "-co", "--exclude-standard"], cwd=ROOT,
                            capture_output=True, text=True, check=True).stdout.splitlines()
    assert [p for p in listed if p.lower().endswith(BINARY_SUFFIXES)] == []
    for folder in ("cad", "src", "slicer", "materials", "tests"):
        found = [p for p in (ROOT / folder).rglob("*") if p.suffix.lower() in BINARY_SUFFIXES]
        assert found == []
