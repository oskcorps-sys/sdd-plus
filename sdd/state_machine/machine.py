"""State machine for SDD+ workflow."""

import os
import yaml
from datetime import datetime, UTC
from pathlib import Path
from typing import Optional, Dict, Any

from sdd import gates
from sdd.schemas.state import StateSnapshotSchema
from sdd.state_machine.transitions import (
    is_transition_allowed,
    TransitionError,
    ALL_STATES,
    ALL_ROLES,
)


class StateMachine:
    """Manages SDD+ state transitions with role-based authorization."""

    STATE_FILE = "sdd/artifacts/STATE_SNAPSHOT.yaml"

    def __init__(self, state_file: Optional[str] = None, agents_yaml_path: str = "AGENTS.yaml"):
        self.state_file = state_file or self.STATE_FILE
        self.agents_yaml_path = agents_yaml_path
        self._state = None
        self._load_state()

    def _load_state(self) -> None:
        """Load state from STATE_SNAPSHOT.yaml."""
        if not Path(self.state_file).exists():
            raise FileNotFoundError(f"State file not found: {self.state_file}")

        with open(self.state_file, "r", encoding="utf-8") as f:
            data = yaml.safe_load(f)

        self._state = StateSnapshotSchema.model_validate(data)

    def _save_state(self) -> None:
        """Save state to STATE_SNAPSHOT.yaml atomically."""
        state_dict = self._state.model_dump(mode="json", exclude_none=False)

        # Use atomic write: write to temp file, then rename
        state_dir = Path(self.state_file).parent
        state_dir.mkdir(parents=True, exist_ok=True)

        tmp_file = f"{self.state_file}.tmp"
        with open(tmp_file, "w", encoding="utf-8") as f:
            yaml.dump(state_dict, f, default_flow_style=False, sort_keys=False, allow_unicode=True)

        # Atomic rename
        os.replace(tmp_file, self.state_file)

    def get_state(self) -> Dict[str, Any]:
        """Get current state snapshot."""
        return {
            "current_phase": self._state.current_phase,
            "current_state": self._state.current_state,
            "last_updated": self._state.last_updated.isoformat(),
            "completed_phases": self._state.completed_phases,
            "locked_at": self._state.locked_at.isoformat() if self._state.locked_at else None,
        }

    def transition(self, to_state: str, role: str, executor: Optional[str] = None,
                   approved_by: Optional[str] = None) -> Dict[str, Any]:
        """
        Attempt a state transition.

        Args:
            to_state: Target state
            role: Requester role (implementer or auditor)

        Returns:
            Dict with success flag and transition details

        Raises:
            TransitionError: If transition not allowed for role
            ValueError: If state is invalid
        """
        if to_state not in ALL_STATES:
            raise ValueError(f"Invalid state: {to_state}")
        if role not in ALL_ROLES:
            raise ValueError(f"Invalid role: {role}")

        from_state = self._state.current_state

        # Check if transition is allowed
        is_allowed, allowed_roles = is_transition_allowed(
            from_state, to_state, role, agents_yaml_path=self.agents_yaml_path
        )

        if not is_allowed:
            raise TransitionError(from_state, to_state, role, allowed_roles)

        state_path = Path(self.state_file).resolve()
        in_project = state_path.parent.name == "artifacts"
        root = state_path.parents[2] if in_project else state_path.parent
        snapshot = self._state.model_dump(mode="json")
        gates.check_transition(root, snapshot, to_state, executor, approved_by)

        # Perform transition
        old_state = from_state
        if to_state == "LOCKED":
            self._state.lock = gates.fingerprint(gates.disk_reader(root), self._state.current_phase)
            self._state.locked_by = approved_by
        if to_state == "AUDITING":
            self._state.implementer = executor
        if from_state == "AUDITING" and to_state == "IMPLEMENTING":
            rejected = gates.rejected_commit(root, gates.disk_reader(root), snapshot)
            counted = list(getattr(self._state, "rejections", None) or [])
            if rejected and rejected not in counted:
                self._state.rejections = counted + [rejected]
        self._state.current_state = to_state
        self._state.last_updated = datetime.now(UTC)

        # Track completed phases on certain transitions
        if to_state == "COMPLETED" and self._state.current_phase not in self._state.completed_phases:
            self._state.completed_phases.append(self._state.current_phase)

        # Set locked_at if transitioning to LOCKED
        if to_state == "LOCKED":
            self._state.locked_at = datetime.now(UTC)

        # Persist to disk
        self._save_state()

        return {
            "success": True,
            "from_state": old_state,
            "to_state": to_state,
            "timestamp": self._state.last_updated.isoformat(),
        }

    def start_new_phase(self, next_phase: int) -> Dict[str, Any]:
        """Start a new phase. Caller must verify current_state == COMPLETED."""
        old_phase = self._state.current_phase
        if old_phase not in self._state.completed_phases:
            self._state.completed_phases.append(old_phase)
        self._state.current_phase = next_phase
        self._state.current_state = "DRAFT"
        self._state.locked_at = None
        self._clear_lock()
        self._state.last_updated = datetime.now(UTC)
        self._save_state()
        return {
            "old_phase": old_phase,
            "new_phase": next_phase,
            "timestamp": self._state.last_updated.isoformat(),
        }

    def _clear_lock(self) -> None:
        self._state.lock = None
        self._state.implementer = None
        self._state.rejections = []

    def amend(self, approved_by: str, reason: str) -> None:
        """Human-approved contract change: unlock, record it, restart."""
        if not approved_by.strip() or not reason.strip():
            raise ValueError("amend needs a human name and a reason")
        history = list(getattr(self._state, "amendments", []))
        history.append({
            "phase": self._state.current_phase, "approved_by": approved_by,
            "reason": reason, "at": datetime.now(UTC).isoformat(),
            "previous_lock": getattr(self._state, "lock", None),
        })
        self._state.amendments = history
        self._clear_lock()
        self._state.locked_at = None
        self._state.current_state = "DRAFT"
        self._state.last_updated = datetime.now(UTC)
        self._save_state()

    def force_reset_to_draft(self, role: str) -> Dict[str, Any]:
        """
        Emergency reset to DRAFT state (auditor only).

        Args:
            role: Must be 'auditor'

        Returns:
            Dict with reset confirmation
        """
        if role != "auditor":
            raise TransitionError(self._state.current_state, "DRAFT", role, ["auditor"])

        old_state = self._state.current_state
        self._state.current_state = "DRAFT"
        self._state.last_updated = datetime.now(UTC)
        self._save_state()

        return {
            "success": True,
            "from_state": old_state,
            "to_state": "DRAFT",
            "reason": "Emergency reset",
            "timestamp": self._state.last_updated.isoformat(),
        }
