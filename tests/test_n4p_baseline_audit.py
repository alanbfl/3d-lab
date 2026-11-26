"""Hygiene tests for firmware/neptune4pro/baseline_audit.md (offline).

SC-01 happy path: audit document has all sections and a valid SHA-256.
SC-02 no-op: tests are offline and never contact the printer.
SC-03 edge conflict: no IPv4, URL, secret, binary or raw backup tracked.
SC-04 failure recovery: leaky or incomplete text is rejected.
"""

import re
import socket
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
FW_DIR = ROOT / "firmware" / "neptune4pro"
AUDIT = FW_DIR / "baseline_audit.md"

REQUIRED_HEADINGS = (
    "Capture Metadata",
    "Static Linter Verdict",
    "Stock Hardware and Firmware Inventory",
    "Managed Override Readiness",
    "Prioritized Optimization Recommendations",
)
SHA_RE = re.compile(r"\b[0-9a-f]{64}\b")
IPV4_RE = re.compile(r"\b\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3}\b")
URL_RE = re.compile(r"https?://", re.IGNORECASE)
SECRET_RE = re.compile(r"bearer|token|api[_-]?key|password", re.IGNORECASE)
MACRO_MARKERS = ("idle_timeout", "RESUME", "heater_bed1")
PID_MARKERS = ("22.252", "67.368", "72.296")
FORBIDDEN_SUFFIXES = {".bak", ".cfg", ".db", ".sqlite", ".png", ".pdf", ".zip", ".bin"}


def validate_audit_text(text: str) -> list[str]:
    """Return a list of violations; empty means the text is acceptable."""
    problems = []
    if not text.isascii():
        problems.append("non-ASCII bytes")
    if "\r" in text:
        problems.append("CR bytes")
    if len(text.splitlines()) >= 500:
        problems.append("500 lines or more")
    if not SHA_RE.search(text):
        problems.append("missing 64-hex SHA-256")
    for heading in REQUIRED_HEADINGS:
        if heading not in text:
            problems.append("missing heading: " + heading)
    for marker in MACRO_MARKERS:
        if marker not in text:
            problems.append("missing macro marker: " + marker)
    for marker in PID_MARKERS:
        if marker not in text:
            problems.append("missing PID marker: " + marker)
    if IPV4_RE.search(text):
        problems.append("IPv4 literal")
    if URL_RE.search(text):
        problems.append("URL")
    if SECRET_RE.search(text):
        problems.append("secret or token string")
    return problems


@pytest.fixture(scope="module")
def audit_text() -> str:
    return AUDIT.read_bytes().decode("ascii")


def test_sc01_audit_document_valid(audit_text):
    assert AUDIT.is_file()
    assert validate_audit_text(audit_text) == []


def test_sc01_required_sections_and_metrics(audit_text):
    for heading in REQUIRED_HEADINGS:
        assert "## " + heading in audit_text
    assert "klippy_state: ready" in audit_text
    assert "neptune4pro_stock" in audit_text
    assert "NO_OP_IDENTICAL" in audit_text


def test_sc01_macro_hardening_markers_and_sha_chain(audit_text):
    for marker in MACRO_MARKERS:
        assert marker in audit_text
    assert "G1 E22 F200" in audit_text
    assert "TARGET above 0" in " ".join(audit_text.split())
    assert len(set(SHA_RE.findall(audit_text))) >= 3


def test_sc02_offline_no_network(monkeypatch, audit_text):
    def blocked(*args, **kwargs):
        raise AssertionError("network call attempted")

    monkeypatch.setattr(socket, "create_connection", blocked)
    monkeypatch.setattr(socket.socket, "connect", blocked)
    assert validate_audit_text(audit_text) == []


def test_sc03_no_raw_or_binary_artifacts_in_firmware_dir():
    offenders = [
        p.name
        for p in FW_DIR.rglob("*")
        if p.is_file() and p.suffix.lower() in FORBIDDEN_SUFFIXES
    ]
    assert offenders == []


def test_sc03_all_firmware_files_ascii_lf_short():
    for path in FW_DIR.rglob("*"):
        if path.is_file():
            raw = path.read_bytes()
            assert raw.isascii(), path.name
            assert b"\r" not in raw, path.name
            assert raw.count(b"\n") < 500, path.name


@pytest.mark.parametrize(
    "mutation, expected",
    [
        ("host 192.0.2.10 reachable", "IPv4 literal"),
        ("see https://printer.example/files", "URL"),
        ("Authorization: Bearer abc123", "secret or token string"),
        ("api_key = value", "secret or token string"),
        ("non-ascii " + chr(233), "non-ASCII bytes"),
        ("line\r", "CR bytes"),
    ],
)
def test_sc04_leaky_text_rejected(audit_text, mutation, expected):
    assert expected in validate_audit_text(audit_text + "\n" + mutation + "\n")


def test_sc04_missing_sha_rejected(audit_text):
    stripped = SHA_RE.sub("REDACTED", audit_text)
    assert "missing 64-hex SHA-256" in validate_audit_text(stripped)


@pytest.mark.parametrize("heading", REQUIRED_HEADINGS)
def test_sc04_missing_heading_rejected(audit_text, heading):
    broken = audit_text.replace(heading, "Removed")
    assert "missing heading: " + heading in validate_audit_text(broken)


@pytest.mark.parametrize("marker", MACRO_MARKERS)
def test_sc04_missing_macro_marker_rejected(audit_text, marker):
    broken = audit_text.replace(marker, "Removed")
    assert "missing macro marker: " + marker in validate_audit_text(broken)


def test_sc01_active_calibrated_pid_markers(audit_text):
    for marker in PID_MARKERS:
        assert marker in audit_text
    assert len(set(SHA_RE.findall(audit_text))) >= 5


@pytest.mark.parametrize("marker", PID_MARKERS)
def test_sc04_missing_pid_marker_rejected(audit_text, marker):
    broken = audit_text.replace(marker, "Removed")
    assert "missing PID marker: " + marker in validate_audit_text(broken)
