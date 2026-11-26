"""Parametric tolerance and fastener clearance calibration gauge with a matching test peg."""

from __future__ import annotations

import math
from dataclasses import asdict, dataclass
from typing import Any

from build123d import Align, Axis, Box, Cylinder, Part, Pos, chamfer

_BASE = (Align.MIN, Align.MIN, Align.MIN)
_CENTER_BASE = (Align.CENTER, Align.CENTER, Align.MIN)
_MAX_CLEARANCE_MM = 2.0
_MAX_FEATURE_MM = 100.0


@dataclass(frozen=True)
class ClearanceGaugeSpec:
    clearances_mm: tuple[float, ...] = (0.10, 0.15, 0.20, 0.25, 0.30)
    peg_diameter_mm: float = 6.0
    plate_thickness_mm: float = 6.0
    min_wall_mm: float = 2.5
    bottom_chamfer_mm: float = 0.4
    fastener_holes_mm: tuple[float, ...] = (3.2, 3.4, 4.3)
    peg_height_mm: float = 16.0
    tip_chamfer_mm: float = 0.8
    flange_width_mm: float = 3.0
    flange_height_mm: float = 2.0

    def __post_init__(self) -> None:
        scalars = {
            "peg_diameter_mm": self.peg_diameter_mm,
            "plate_thickness_mm": self.plate_thickness_mm,
            "min_wall_mm": self.min_wall_mm,
            "peg_height_mm": self.peg_height_mm,
            "tip_chamfer_mm": self.tip_chamfer_mm,
            "flange_width_mm": self.flange_width_mm,
            "flange_height_mm": self.flange_height_mm,
        }
        for name, value in scalars.items():
            _require(_finite(value) and 0.0 < value <= _MAX_FEATURE_MM, f"{name} must be in (0, {_MAX_FEATURE_MM}]")
        _require(_finite(self.bottom_chamfer_mm) and self.bottom_chamfer_mm >= 0.0,
                 "bottom_chamfer_mm must be >= 0")
        _require(len(self.clearances_mm) > 0, "clearances_mm must not be empty")
        _require(all(_finite(c) and 0.0 < c <= _MAX_CLEARANCE_MM for c in self.clearances_mm),
                 f"clearances_mm values must be in (0, {_MAX_CLEARANCE_MM}]")
        _require(list(self.clearances_mm) == sorted(set(self.clearances_mm)),
                 "clearances_mm must be strictly ascending")
        _require(len(self.fastener_holes_mm) > 0, "fastener_holes_mm must not be empty")
        _require(all(_finite(d) and 0.0 < d <= _MAX_FEATURE_MM for d in self.fastener_holes_mm),
                 f"fastener_holes_mm values must be in (0, {_MAX_FEATURE_MM}]")
        _require(self.peg_height_mm > self.plate_thickness_mm, "peg_height_mm must exceed plate_thickness_mm")
        _require(self.bottom_chamfer_mm < min(self.min_wall_mm, self.plate_thickness_mm / 2.0,
                                              self.flange_height_mm, self.flange_width_mm),
                 "bottom_chamfer_mm must be smaller than min_wall, half plate, and flange dimensions")
        _require(self.tip_chamfer_mm < self.peg_diameter_mm / 2.0, "tip_chamfer_mm must be below peg radius")

    @property
    def test_hole_diameters_mm(self) -> tuple[float, ...]:
        return tuple(round(self.peg_diameter_mm + 2.0 * c, 6) for c in self.clearances_mm)


@dataclass(frozen=True)
class CalibrationPart:
    name: str
    shape: Part
    declared_walls_mm: tuple[float, ...]
    declared_clearances_mm: tuple[float, ...]
    spec_metadata: dict[str, Any]


@dataclass(frozen=True)
class _Hole:
    x: float
    y: float
    diameter: float


def _finite(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(f"ClearanceGaugeSpec: {message}")


def _row(diameters: tuple[float, ...], start_x: float, center_y: float, gap: float) -> list[_Hole]:
    holes: list[_Hole] = []
    cursor = start_x
    for diameter in diameters:
        holes.append(_Hole(cursor + diameter / 2.0, center_y, diameter))
        cursor += diameter + gap
    return holes


def _layout(spec: ClearanceGaugeSpec) -> tuple[float, float, list[_Hole]]:
    """Two rows (tolerance holes, fastener holes) separated by 2 x min_wall webs and margins."""
    margin = gap = 2.0 * spec.min_wall_mm
    test_d = spec.test_hole_diameters_mm
    fast_d = spec.fastener_holes_mm
    row_lengths = [sum(d) + gap * (len(d) - 1) for d in (test_d, fast_d)]
    length = 2.0 * margin + max(row_lengths)
    width = 2.0 * margin + max(test_d) + gap + max(fast_d)
    row_a_y = margin + max(test_d) / 2.0
    row_b_y = margin + max(test_d) + gap + max(fast_d) / 2.0
    holes = _row(test_d, margin, row_a_y, gap) + _row(fast_d, margin, row_b_y, gap)
    return length, width, holes


def _gauge_walls(length: float, width: float, holes: list[_Hole], thickness: float) -> tuple[float, ...]:
    walls = [thickness]
    for hole in holes:
        radius = hole.diameter / 2.0
        walls.append(min(hole.x - radius, length - hole.x - radius, hole.y - radius, width - hole.y - radius))
    for index, first in enumerate(holes):
        for second in holes[index + 1:]:
            centers = math.hypot(second.x - first.x, second.y - first.y)
            walls.append(centers - (first.diameter + second.diameter) / 2.0)
    return tuple(round(wall, 6) for wall in walls)


def build_clearance_gauge(spec: ClearanceGaugeSpec) -> Part:
    """Flat plate with bottom-chamfered perimeter, stepped peg clearance holes, and fastener holes."""
    length, width, holes = _layout(spec)
    thickness = spec.plate_thickness_mm
    plate = Box(length, width, thickness, align=_BASE)
    if spec.bottom_chamfer_mm > 0.0:
        plate = chamfer(plate.edges().group_by(Axis.Z)[0], length=spec.bottom_chamfer_mm)
    for hole in holes:
        plate -= Pos(hole.x, hole.y, thickness / 2.0) * Cylinder(hole.diameter / 2.0, thickness + 2.0)
    return Part(plate.wrapped) if not isinstance(plate, Part) else plate


def build_test_peg(spec: ClearanceGaugeSpec) -> Part:
    """Flat-bottom flanged peg with a chamfered insertion tip; prints upright without supports."""
    flange_d = spec.peg_diameter_mm + 2.0 * spec.flange_width_mm
    flange = Cylinder(flange_d / 2.0, spec.flange_height_mm, align=_CENTER_BASE)
    if spec.bottom_chamfer_mm > 0.0:
        flange = chamfer(flange.edges().group_by(Axis.Z)[0], length=spec.bottom_chamfer_mm)
    shaft = Pos(0.0, 0.0, spec.flange_height_mm) * Cylinder(
        spec.peg_diameter_mm / 2.0, spec.peg_height_mm, align=_CENTER_BASE
    )
    peg = flange + shaft
    peg = chamfer(peg.edges().group_by(Axis.Z)[-1], length=spec.tip_chamfer_mm)
    return Part(peg.wrapped) if not isinstance(peg, Part) else peg


def build_calibration_set(spec: ClearanceGaugeSpec | None = None) -> tuple[CalibrationPart, CalibrationPart]:
    """Build gauge and peg with their declared walls and clearances for cad_engine validation."""
    spec = spec or ClearanceGaugeSpec()
    length, width, holes = _layout(spec)
    metadata = asdict(spec)
    gauge = CalibrationPart(
        name="clearance_gauge",
        shape=build_clearance_gauge(spec),
        declared_walls_mm=_gauge_walls(length, width, holes, spec.plate_thickness_mm),
        declared_clearances_mm=tuple(spec.clearances_mm),
        spec_metadata={"part": "clearance_gauge", **metadata},
    )
    peg = CalibrationPart(
        name="clearance_test_peg",
        shape=build_test_peg(spec),
        declared_walls_mm=(spec.flange_width_mm, spec.flange_height_mm, spec.peg_diameter_mm),
        declared_clearances_mm=(),
        spec_metadata={"part": "clearance_test_peg", **metadata},
    )
    return gauge, peg
