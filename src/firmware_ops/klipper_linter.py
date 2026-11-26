"""Static Klipper safety linter: thermal limits, TMC currents, pin conflicts, SAVE_CONFIG integrity.

Full configs (printer.cfg) must declare every thermal limit and run_current.
Managed overrides (managed_*.cfg) are partial: Klipper merges them over
printer.cfg, so only the keys they declare are range-checked.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path

PROFILE_GENERIC = "generic"
PROFILE_N4P_STOCK = "neptune4pro_stock"
PROFILES = (PROFILE_GENERIC, PROFILE_N4P_STOCK)
EXTRUDER_MIN_TEMP_RANGE_C = (1.0, 40.0)
EXTRUDER_MAX_TEMP_WARN_C = 310.0
EXTRUDER_MAX_TEMP_LIMIT_C = 320.0
BED_MIN_TEMP_RANGE_C = (1.0, 40.0)
BED_MAX_TEMP_WARN_C = 125.0
BED_MAX_TEMP_LIMIT_C = 130.0
TMC_RUN_CURRENT_MAX_A = 1.50
N4P_TMC_RUN_CURRENT_WARN_A = 1.00
TMC_DRIVERS = ("tmc2208", "tmc2209", "tmc2225", "tmc5160")
MIN_ROLLBACK_PLAN_CHARS = 20
FLASH_CHECK_PATH = "firmware_flash"
_PLACEHOLDER_PLANS = ("tbd", "todo", "none", "n/a", "na", "later", "unknown")
_MANAGED_RE = re.compile(r"^managed_[A-Za-z0-9_-]+\.cfg$")
_SECTION_RE = re.compile(r"^\[([^\]]+)\]\s*(?:[#;].*)?$")
_OPTION_RE = re.compile(r"^([A-Za-z0-9_]+)\s*[:=]\s*(.*)$")
_INLINE_COMMENT_RE = re.compile(r"\s[#;]")
_EXTRUDER_RE = re.compile(r"^extruder\d*$")
_SAVE_CONFIG_RE = re.compile(r"^#\*#.*SAVE_CONFIG")
_PIN_PREFIXES = "^~!"
_IGNORED_PIN_KEY_PREFIXES = ("spi_software_", "i2c_software_")
_SHARED_UART_KEYS = ("uart_pin", "tx_pin")


class LintSeverity(StrEnum):
    ERROR = "ERROR"
    WARN = "WARN"


@dataclass(frozen=True)
class LintFinding:
    path: str
    line: int
    col: int
    severity: LintSeverity
    code: str
    message: str

    def format_posix(self) -> str:
        return f"{self.path}:{self.line}:{self.col}: [{self.severity.value}] {self.code}: {self.message}"


@dataclass(frozen=True)
class LintReport:
    findings: tuple[LintFinding, ...] = ()

    @property
    def error_count(self) -> int:
        return sum(1 for item in self.findings if item.severity == LintSeverity.ERROR)

    @property
    def warn_count(self) -> int:
        return sum(1 for item in self.findings if item.severity == LintSeverity.WARN)

    @property
    def ok(self) -> bool:
        return self.error_count == 0

    def codes(self) -> tuple[str, ...]:
        return tuple(item.code for item in self.findings)

    def format_lines(self) -> tuple[str, ...]:
        return tuple(item.format_posix() for item in self.findings)


@dataclass
class ConfigSection:
    name: str
    line: int
    options: dict[str, tuple[str, int]] = field(default_factory=dict)

    @property
    def kind(self) -> str:
        return self.name.split(" ", 1)[0]


@dataclass(frozen=True)
class ParsedConfig:
    sections: tuple[ConfigSection, ...]
    save_config: str | None
    save_config_line: int | None


def is_managed_filename(name: str) -> bool:
    return bool(_MANAGED_RE.match(name or ""))


def _basename(path: str) -> str:
    return re.split(r"[\\/]", path)[-1]


def split_save_config(text: str) -> tuple[str, str | None, int | None]:
    """Split text at the first #*# SAVE_CONFIG marker: (body, block or None, 1-based marker line)."""
    offset = 0
    for index, line in enumerate(text.splitlines(keepends=True)):
        if _SAVE_CONFIG_RE.match(line.strip()):
            return text[:offset], text[offset:], index + 1
        offset += len(line)
    return text, None, None


def extract_save_config_block(text: str) -> str | None:
    return split_save_config(text)[1]


def parse_klipper_config(text: str) -> ParsedConfig:
    """Parse INI-style sections with 1-based line numbers; indented lines are value continuations."""
    body, block, block_line = split_save_config(text)
    sections: list[ConfigSection] = []
    current: ConfigSection | None = None
    for lineno, raw in enumerate(body.splitlines(), start=1):
        stripped = raw.strip()
        if not stripped or stripped[0] in "#;" or raw[0] in " \t":
            continue
        header = _SECTION_RE.match(stripped)
        if header:
            current = ConfigSection(" ".join(header.group(1).lower().split()), lineno)
            sections.append(current)
            continue
        option = _OPTION_RE.match(raw)
        if option and current is not None:
            value = _INLINE_COMMENT_RE.split(option.group(2), maxsplit=1)[0].strip()
            current.options[option.group(1).lower()] = (value, lineno)
    return ParsedConfig(tuple(sections), block, block_line)


def _finding(path: str, line: int, severity: LintSeverity, code: str, message: str) -> LintFinding:
    return LintFinding(path, line, 1, severity, code, message)


def _float(raw: str) -> float | None:
    try:
        return float(raw)
    except ValueError:
        return None


def _numeric_options(path: str, section: ConfigSection, keys: tuple[str, ...], complete: bool,
                     missing_code: str, out: list[LintFinding]) -> dict[str, tuple[float, int]]:
    values: dict[str, tuple[float, int]] = {}
    for key in keys:
        if key not in section.options:
            if complete:
                out.append(_finding(path, section.line, LintSeverity.ERROR, missing_code,
                                    f"[{section.name}] {key} is required"))
            continue
        raw, line = section.options[key]
        number = _float(raw)
        if number is None:
            out.append(_finding(path, line, LintSeverity.ERROR, "VALUE_NOT_NUMERIC",
                                f"[{section.name}] {key} must be numeric"))
            continue
        values[key] = (number, line)
    return values


def _check_heater(path: str, section: ConfigSection, min_range: tuple[float, float], warn_max: float,
                  limit_max: float, complete: bool, out: list[LintFinding]) -> None:
    values = _numeric_options(path, section, ("min_temp", "max_temp"), complete, "THERMAL_LIMIT_MISSING", out)
    name = section.name
    if "min_temp" in values:
        low, line = values["min_temp"]
        if not min_range[0] <= low <= min_range[1]:
            out.append(_finding(path, line, LintSeverity.ERROR, "THERMAL_MIN_TEMP_RANGE",
                                f"[{name}] min_temp {low:g} outside {min_range[0]:g}..{min_range[1]:g} C"))
    if "max_temp" in values:
        high, line = values["max_temp"]
        if high > limit_max:
            out.append(_finding(path, line, LintSeverity.ERROR, "THERMAL_MAX_TEMP_LIMIT",
                                f"[{name}] max_temp {high:g} exceeds hard limit {limit_max:g} C"))
        elif high > warn_max:
            out.append(_finding(path, line, LintSeverity.WARN, "THERMAL_MAX_TEMP_HIGH",
                                f"[{name}] max_temp {high:g} above recommended {warn_max:g} C"))
        if "min_temp" in values and high <= values["min_temp"][0]:
            out.append(_finding(path, line, LintSeverity.ERROR, "THERMAL_RANGE_INVERTED",
                                f"[{name}] max_temp must exceed min_temp"))


def _check_tmc(path: str, section: ConfigSection, profile: str, complete: bool, out: list[LintFinding]) -> None:
    values = _numeric_options(path, section, ("run_current",), complete, "TMC_RUN_CURRENT_MISSING", out)
    holds = _numeric_options(path, section, ("hold_current",), False, "TMC_HOLD_CURRENT_MISSING", out)
    run = values.get("run_current")
    if run is not None:
        amps, line = run
        if not 0 < amps <= TMC_RUN_CURRENT_MAX_A:
            out.append(_finding(path, line, LintSeverity.ERROR, "TMC_RUN_CURRENT_RANGE",
                                f"[{section.name}] run_current {amps:g} A outside (0, {TMC_RUN_CURRENT_MAX_A:g}] A"))
        elif profile == PROFILE_N4P_STOCK and amps > N4P_TMC_RUN_CURRENT_WARN_A:
            out.append(_finding(path, line, LintSeverity.WARN, "TMC_RUN_CURRENT_HIGH",
                                f"[{section.name}] run_current {amps:g} A above stock N4P "
                                f"{N4P_TMC_RUN_CURRENT_WARN_A:g} A"))
    hold = holds.get("hold_current")
    if hold is not None and run is not None and hold[0] > run[0]:
        out.append(_finding(path, hold[1], LintSeverity.ERROR, "TMC_HOLD_EXCEEDS_RUN",
                            f"[{section.name}] hold_current {hold[0]:g} A exceeds run_current {run[0]:g} A"))


def _normalize_pin(raw: str) -> str | None:
    pin = raw.strip().lower()
    while pin and pin[0] in _PIN_PREFIXES:
        pin = pin[1:].strip()
    if not pin or "virtual_endstop" in pin or pin.startswith("multi_pin:"):
        return None
    if pin.startswith("mcu:"):
        pin = pin[len("mcu:"):]
    return pin or None


def _pins_for(key: str, value: str) -> list[str]:
    if key == "pins":
        parts = value.split(",")
    elif key == "pin" or key.endswith("_pin"):
        parts = [value]
    else:
        return []
    return [pin for pin in (_normalize_pin(part) for part in parts) if pin]


def _check_pins(path: str, sections: tuple[ConfigSection, ...], out: list[LintFinding]) -> None:
    allowed: set[str] = set()
    for section in sections:
        if section.kind == "duplicate_pin_override" and "pins" in section.options:
            allowed.update(_pins_for("pins", section.options["pins"][0]))
    owners: dict[str, tuple[str, int]] = {}
    for section in sections:
        if section.kind == "duplicate_pin_override":
            continue
        for key, (value, line) in section.options.items():
            if key.startswith(_IGNORED_PIN_KEY_PREFIXES):
                continue
            if key in _SHARED_UART_KEYS and "uart_address" in section.options:
                continue
            for pin in _pins_for(key, value):
                if pin in allowed:
                    continue
                first = owners.setdefault(pin, (section.name, line))
                if first[0] != section.name:
                    out.append(_finding(path, line, LintSeverity.ERROR, "DUPLICATE_PIN",
                                        f"pin {pin} in [{section.name}] conflicts with [{first[0]}] "
                                        f"at line {first[1]}"))


def lint_config_text(text: str, path: str = "printer.cfg", profile: str = PROFILE_N4P_STOCK) -> LintReport:
    """Lint one Klipper config text and return findings sorted by line."""
    if profile not in PROFILES:
        raise ValueError(f"unknown lint profile; expected one of {', '.join(PROFILES)}")
    parsed = parse_klipper_config(text)
    managed = is_managed_filename(_basename(path))
    complete = not managed
    out: list[LintFinding] = []
    for section in parsed.sections:
        if _EXTRUDER_RE.match(section.kind) and section.name == section.kind:
            _check_heater(path, section, EXTRUDER_MIN_TEMP_RANGE_C, EXTRUDER_MAX_TEMP_WARN_C,
                          EXTRUDER_MAX_TEMP_LIMIT_C, complete, out)
        elif section.name == "heater_bed" or section.kind == "heater_generic":
            _check_heater(path, section, BED_MIN_TEMP_RANGE_C, BED_MAX_TEMP_WARN_C, BED_MAX_TEMP_LIMIT_C,
                          complete, out)
        elif section.kind in TMC_DRIVERS:
            _check_tmc(path, section, profile, complete, out)
        elif section.kind == "update_manager" and profile == PROFILE_N4P_STOCK:
            out.append(_finding(path, section.line, LintSeverity.ERROR, "STOCK_N4P_UPDATE_MANAGER_BLOCKED",
                                f"[{section.name}] is blocked on the stock Neptune 4 Pro"))
    _check_pins(path, parsed.sections, out)
    if managed and parsed.save_config is not None:
        out.append(_finding(path, parsed.save_config_line or 1, LintSeverity.ERROR, "SAVE_CONFIG_IN_MANAGED",
                            "SAVE_CONFIG block must live only in printer.cfg"))
    return LintReport(tuple(sorted(out, key=lambda item: (item.line, item.code))))


def lint_config_file(path: str | Path, profile: str = PROFILE_N4P_STOCK) -> LintReport:
    file_path = Path(path)
    text = file_path.read_bytes().decode("utf-8", errors="replace")
    return lint_config_text(text, str(file_path), profile)


def verify_save_config_preserved(before_text: str, after_text: str, path: str = "printer.cfg") -> LintReport:
    """ERROR SAVE_CONFIG_MODIFIED when an existing SAVE_CONFIG block is removed or changed."""
    before = extract_save_config_block(before_text)
    if before is None:
        return LintReport()
    _, after, after_line = split_save_config(after_text)
    if after == before:
        return LintReport()
    detail = "removed" if after is None else "modified"
    return LintReport((_finding(path, after_line or 1, LintSeverity.ERROR, "SAVE_CONFIG_MODIFIED",
                                f"SAVE_CONFIG block {detail}; it must stay byte-identical"),))


def validate_flash_preconditions(human_maintenance_ack: bool, rollback_plan: str | None) -> LintReport:
    """Firmware flashing requires an explicit human ACK and a concrete documented rollback plan."""
    out: list[LintFinding] = []
    if human_maintenance_ack is not True:
        out.append(_finding(FLASH_CHECK_PATH, 1, LintSeverity.ERROR, "FLASH_ACK_REQUIRED",
                            "explicit human maintenance ACK is required before flashing"))
    plan = (rollback_plan or "").strip()
    if len(plan) < MIN_ROLLBACK_PLAN_CHARS or plan.lower() in _PLACEHOLDER_PLANS:
        out.append(_finding(FLASH_CHECK_PATH, 1, LintSeverity.ERROR, "FLASH_ROLLBACK_PLAN_REQUIRED",
                            "a concrete rollback plan (spare eMMC or documented physical recovery steps) "
                            f"of at least {MIN_ROLLBACK_PLAN_CHARS} characters is required"))
    return LintReport(tuple(out))
