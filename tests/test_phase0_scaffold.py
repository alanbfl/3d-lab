"""Phase 0 scaffold verification. SC-01..SC-04 tags map to the order matrix."""

import json
import re
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
VENV_PY = ROOT / ".venv" / "Scripts" / "python.exe"
LINTER = Path("C:/The_Hive/scripts/knowledge_linter.py")

ENV_KEYS = [
    "N4P_MOONRAKER_URL", "N4P_SSH_HOST", "N4P_SSH_USER", "N4P_SSH_KEY",
    "CC_SDCP_HOST", "CC_SDCP_PORT", "LAB3D_REQUEST_TIMEOUT", "LAB3D_DATA_DIR",
    "LAB3D_DB_PATH", "HAOS_URL", "HAOS_TOKEN", "HAOS_REQUEST_TIMEOUT",
    "HAOS_NOTIFY_SERVICE", "HAOS_N4P_PLUG_ENTITY", "HAOS_CC_PLUG_ENTITY",
    "HAOS_SMOKE_SENSOR_ENTITY", "LAB3D_RUN_LIVE_TESTS",
]
EMPTY_KEYS = [
    "HAOS_TOKEN", "HAOS_URL", "N4P_MOONRAKER_URL", "N4P_SSH_HOST",
    "N4P_SSH_USER", "N4P_SSH_KEY", "CC_SDCP_HOST", "HAOS_NOTIFY_SERVICE",
    "HAOS_N4P_PLUG_ENTITY", "HAOS_CC_PLUG_ENTITY", "HAOS_SMOKE_SENSOR_ENTITY",
]
IGNORED = [
    ".env", "data/lab3d.db", "data/exports/part.step", ".venv/pyvenv.cfg",
    "sample.step", "sample.3mf", "sample.stl", "sample.gcode", "sample.blend",
    "sample.db",
]
TRACKED = [
    "IDEA.md", "TASKS.md", "AUDIT.md", "CLAUDE.md", "AGENTS.md",
    "pyproject.toml", ".env.example", "tests/test_phase0_scaffold.py",
]


def _git(*args):
    return subprocess.run(
        ["git", "-C", str(ROOT), *args], capture_output=True, text=True, check=False
    )


def _pyproject():
    return tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="ascii"))


def _env_pairs():
    pairs = {}
    for line in (ROOT / ".env.example").read_text(encoding="ascii").splitlines():
        if line.strip() and not line.startswith("#"):
            key, _, value = line.partition("=")
            pairs[key.strip()] = value.strip()
    return pairs


def test_sc01_git_root_isolated():
    """SC-01: repository root resolves to the 3d workspace."""
    top = _git("rev-parse", "--show-toplevel").stdout.strip()
    assert Path(top).resolve() == ROOT
    assert (ROOT / ".git").is_dir()


def test_sc01_pyproject_contract():
    """SC-01: pyproject declares Python 3.12, deps, groups, and uv settings."""
    data = _pyproject()
    assert data["project"]["requires-python"] == ">=3.12,<3.13"
    names = {re.split(r"[<>=]", d)[0] for d in data["project"]["dependencies"]}
    assert names == {"pydantic", "httpx", "pyyaml", "websockets"}
    extras = data["project"]["optional-dependencies"]
    assert {re.split(r"[<>=]", d)[0] for d in extras["cad"]} == {"build123d", "trimesh"}
    assert {re.split(r"[<>=]", d)[0] for d in extras["dev"]} == {"pytest"}
    assert data["tool"]["uv"]["package"] is False
    assert data["tool"]["pytest"]["ini_options"]["testpaths"] == ["tests"]
    assert data["tool"]["pytest"]["ini_options"]["pythonpath"] == ["src"]
    assert (ROOT / ".python-version").read_bytes() == b"3.12\n"


@pytest.mark.parametrize("rel", ["data/exports", "data/scans", "src"])
def test_sc01_directories_exist(rel):
    """SC-01: local data and source directories exist."""
    assert (ROOT / rel).is_dir()


def test_sc01_venv_python_and_packages():
    """SC-01: venv interpreter is 3.12 and runtime packages import."""
    assert VENV_PY.is_file()
    version = subprocess.run(
        [str(VENV_PY), "-c", "import platform;print(platform.python_version())"],
        capture_output=True, text=True, check=True,
    ).stdout.strip()
    assert version.startswith("3.12")
    code = (
        "import importlib.metadata as m;"
        "print([m.version(n) for n in "
        "('pytest','pydantic','httpx','pyyaml','websockets')])"
    )
    out = subprocess.run(
        [str(VENV_PY), "-c", code], capture_output=True, text=True, check=True
    )
    assert len(eval(out.stdout)) == 5


@pytest.mark.parametrize("rel", IGNORED)
def test_sc02_paths_ignored(rel):
    """SC-02: secrets and binary artifacts are gitignored."""
    assert _git("check-ignore", "-q", rel).returncode == 0


def test_sc02_env_example_keys_and_values():
    """SC-02: 17 keys, empty secret and endpoint values, no IPs or hostnames."""
    pairs = _env_pairs()
    assert list(pairs) == ENV_KEYS
    for key in EMPTY_KEYS:
        assert pairs[key] == "", key
    for value in pairs.values():
        assert not re.search(r"\b\d{1,3}(\.\d{1,3}){3}\b", value)
        if "/" not in value:
            assert not re.search(r"[A-Za-z0-9-]+\.[A-Za-z]{2,}\b", value)
        assert "://" not in value


def test_sc03_retired_rules_dir_absent():
    """SC-03: retired .agents/rules directory stays absent."""
    assert not (ROOT / ".agents" / "rules").exists()


def test_sc03_agents_md_contract():
    """SC-03: AGENTS.md is small, LF, frontmatter-free, with valid references."""
    raw = (ROOT / "AGENTS.md").read_bytes()
    assert len(raw) < 4096
    assert b"\r" not in raw
    assert not raw.startswith(b"---")
    refs = set(re.findall(r"(?<![\w/.:-])\.claude/rules/[\w\-]+\.md", raw.decode("ascii")))
    assert refs
    for ref in refs:
        assert (ROOT / ref).is_file(), ref


def test_sc03_knowledge_linter_clean():
    """SC-03: knowledge linter reports PASS with zero findings."""
    proc = subprocess.run(
        [sys.executable, str(LINTER), "lint", str(ROOT), "--json"],
        capture_output=True, text=True, check=False,
    )
    assert proc.returncode == 0, proc.stdout
    report = json.loads(proc.stdout)
    assert report["verdict"] == "PASS"
    assert report["findings"] == []


@pytest.mark.parametrize("rel", TRACKED)
def test_sc04_governance_files_not_ignored(rel):
    """SC-04: governance files are never ignored (check-ignore exit 1)."""
    assert _git("check-ignore", "-q", rel).returncode == 1


def test_sc04_venv_isolated_from_base():
    """SC-04: the venv interpreter prefix differs from its base prefix."""
    code = "import sys;print(sys.prefix != sys.base_prefix)"
    out = subprocess.run(
        [str(VENV_PY), "-c", code], capture_output=True, text=True, check=True
    )
    assert out.stdout.strip() == "True"
    assert (ROOT / ".venv" / "pyvenv.cfg").is_file()
