"""
Shared pytest fixtures for SDD+ tests.

Fixtures:
  - temp_project: temporary SDD+ project directory
  - sample_contract: example CONTRACT.yaml
  - sample_state: example STATE_SNAPSHOT.yaml
"""

import pytest
from pathlib import Path
import yaml
from typing import Dict, Any


@pytest.fixture
def temp_project(tmp_path: Path) -> Path:
    """Create a temporary SDD+ project structure."""
    # Create directories
    (tmp_path / "sdd" / "artifacts").mkdir(parents=True)
    (tmp_path / "sdd" / "logs").mkdir(parents=True)
    (tmp_path / "sdd" / "schemas").mkdir(parents=True)
    (tmp_path / "sdd" / "validators").mkdir(parents=True)
    (tmp_path / "tests").mkdir(parents=True)
    
    # Create .gitkeep files
    (tmp_path / "sdd" / "logs" / ".gitkeep").touch()
    
    return tmp_path


@pytest.fixture
def sample_contract() -> Dict[str, Any]:
    """Return a valid sample CONTRACT.yaml."""
    return {
        "version": 1.0,
        "phase": 1,
        "contract_id": "contract-phase-1-v1",
        "specification": {
            "title": "Sample contract",
            "description": "A test contract",
            "success_criteria": ["Test passes"],
        },
        "inputs": {
            "test_input": {
                "type": "str",
                "required": True,
                "description": "Test input",
                "example": "test",
            }
        },
        "outputs": {
            "test_output": {
                "type": "dict",
                "description": "Test output",
                "example": {"status": "ok"},
            }
        },
        "constraints": ["No secrets"],
        "assumptions": ["Test environment"],
        "acceptance_tests": [
            {
                "name": "test_happy_path",
                "given": "Valid input",
                "when": "Function called",
                "then": "Returns output",
            }
        ],
    }


@pytest.fixture
def sample_state() -> Dict[str, Any]:
    """Return a valid sample STATE_SNAPSHOT.yaml."""
    return {
        "version": 1.0,
        "current_phase": 1,
        "current_state": "DRAFT",
        "phase_history": [
            {
                "phase": 0,
                "state": "BOOTSTRAP",
                "entered_at": "2025-05-19T00:00:00Z",
                "locked_at": "2025-05-19T02:00:00Z",
                "git_tag": "phase-0-locked",
                "summary": "Bootstrap complete",
            }
        ],
    }


def seed_artifacts(root: Path, phase: int = 1) -> None:
    """Minimal usable SPEC and CONTRACT. The audit now fails without them."""
    art = root / "sdd" / "artifacts"
    art.mkdir(parents=True, exist_ok=True)
    (art / f"PHASE_{phase}_SPEC.yaml").write_text("scope:\n  included: []\n", encoding="utf-8")
    (art / f"PHASE_{phase}_CONTRACT.yaml").write_text(
        "acceptance_tests:\n  - name: test_seeded\n", encoding="utf-8"
    )
    tests = root / "tests"
    tests.mkdir(exist_ok=True)
    (tests / "test_seeded.py").write_text("def test_seeded():\n    pass\n", encoding="utf-8")


def fake_junit(cmd) -> None:
    """What a mocked pytest run would report: every test under tests/ passed."""
    for arg in cmd:
        if str(arg).startswith("--junitxml="):
            names = [
                line.split("(")[0].removeprefix("def ")
                for f in Path("tests").rglob("test_*.py")
                for line in f.read_text(encoding="utf-8").splitlines()
                if line.startswith("def test_")
            ]
            cases = "".join(f'<testcase name="{n}"/>' for n in names)
            Path(arg.split("=", 1)[1]).write_text(f"<testsuite>{cases}</testsuite>")


def seed_lock(state_path: str, phase: int = 1) -> None:
    """Seed artifacts and record their fingerprint, as LOCKED would."""
    state_file = Path(state_path)
    root = state_file.parents[2] if state_file.parent.name == "artifacts" else state_file.parent
    seed_artifacts(root, phase)
    lock(state_file, phase)


def lock(state_file: Path, phase: int = 1) -> None:
    """Record the fingerprint of the artifacts already on disk."""
    from sdd import gates

    root = state_file.parents[2] if state_file.parent.name == "artifacts" else state_file.parent
    data = yaml.safe_load(state_file.read_text(encoding="utf-8"))
    data["lock"] = gates.fingerprint(gates.disk_reader(root), phase)
    state_file.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
