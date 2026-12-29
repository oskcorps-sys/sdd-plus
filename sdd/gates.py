"""Hard gates: rules enforced by code instead of by trusting an agent.

Every check fails closed: missing, unreadable or unknown means "no".

Limits (see docs/GATES.md): executor names are self-declared and local git
hooks can be skipped with --no-verify. Branch protection on the server is the
real lock.
"""

import hashlib
import re
import subprocess
from pathlib import Path
from typing import Callable, Optional

import yaml

MAX_ROUNDS = 3
SEVERITIES = ("blocker", "major", "minor")
PROTECTED_BRANCHES = ("refs/heads/main", "refs/heads/master")
# A light review can never cover these.
PROTECTED_PATHS = (
    "sdd/artifacts/", "sdd/state_machine/", "sdd/schemas/", "sdd/gates.py",
    "sdd/enforcement.py", "sdd/cli/", "sdd/prompts/", ".github/", "AGENTS.yaml",
)
EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"

MODEL_FAMILIES = {
    "anthropic": ("claude", "opus", "sonnet", "haiku", "fable"),
    "openai": ("gpt", "chatgpt", "codex", "openai", "astra", "sol"),
    "google": ("gemini", "gemma"),
    "meta": ("llama",),
    "mistral": ("mistral", "codestral"),
    "deepseek": ("deepseek",),
    "alibaba": ("qwen",),
    "minimax": ("minimax",),
    "human": ("human",),
}

Reader = Callable[[str], Optional[str]]


class GateError(ValueError):
    """A hard gate refused the action."""


def model_family(name: Optional[str]) -> Optional[str]:
    """Family of a model name, or None if unknown or ambiguous."""
    tokens = [t for t in re.split(r"[^a-z]+", (name or "").lower()) if t]
    found = {f for f, keys in MODEL_FAMILIES.items() for t in tokens if t in keys}
    return found.pop() if len(found) == 1 else None


def disk_reader(root: Path) -> Reader:
    def read(path: str) -> Optional[str]:
        target = root / path
        return target.read_text(encoding="utf-8") if target.is_file() else None
    return read


def _git(root: Path, *args: str) -> Optional[str]:
    result = subprocess.run(
        ["git", "-C", str(root), *args], capture_output=True, text=True, encoding="utf-8"
    )
    return result.stdout if result.returncode == 0 else None


def commit_reader(root: Path, sha: str) -> Reader:
    return lambda path: _git(root, "show", f"{sha}:{path}")


def _load(read: Reader, path: str) -> Optional[dict]:
    text = read(path)
    if text is None:
        return None
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError:
        return None
    return data if isinstance(data, dict) else None


def artifact_path(phase: int, kind: str) -> str:
    return f"sdd/artifacts/PHASE_{phase}_{kind}.yaml"


def fingerprint(read: Reader, phase: int) -> dict:
    """SHA-256 of SPEC and CONTRACT. Raises GateError if either is unusable."""
    hashes = {}
    for kind in ("SPEC", "CONTRACT"):
        path = artifact_path(phase, kind)
        if _load(read, path) is None:
            raise GateError(f"{path} is missing or not a YAML mapping")
        text = read(path).replace("\r\n", "\n")
        hashes[kind] = hashlib.sha256(text.encode("utf-8")).hexdigest()
    return hashes


def check_lock(read: Reader, state: dict) -> None:
    """The locked SPEC and CONTRACT must not have changed."""
    phase = state.get("current_phase")
    locked = state.get("lock")
    must_be_locked = state.get("current_state") in ("LOCKED", "IMPLEMENTING", "AUDITING")
    if not locked:
        if must_be_locked:
            raise GateError("state requires a locked contract but no fingerprint is recorded")
        return
    if fingerprint(read, phase) != locked:
        raise GateError(
            "locked SPEC/CONTRACT changed. Restore it, or run `sdd amend` with human approval"
        )


def acceptance_names(read: Reader, phase: int) -> list[str]:
    contract = _load(read, artifact_path(phase, "CONTRACT")) or {}
    tests = contract.get("acceptance_tests") or []
    return [t["name"] for t in tests if isinstance(t, dict) and t.get("name")]


def verdict_errors(data: Optional[dict], read: Reader, required: list[str]) -> list[str]:
    """Why this verdict file cannot be trusted. Empty list means well formed."""
    if data is None:
        return ["verdict file is missing or not a YAML mapping"]
    errors = []
    if not re.fullmatch(r"[0-9a-f]{40}", str(data.get("commit", ""))):
        errors.append("commit must be a full 40-character SHA")
    if model_family(data.get("auditor_model")) is None:
        errors.append("auditor_model is missing or of unknown family")
    if data.get("verdict") not in ("APPROVED", "REJECTED"):
        errors.append("verdict must be APPROVED or REJECTED")
    findings = data.get("findings")
    requirements = data.get("requirements")
    if not isinstance(findings, list) or not isinstance(requirements, list):
        return errors + ["findings and requirements must be lists"]

    def bad_evidence(item: dict) -> bool:
        match = re.fullmatch(r"(.+):(\d+)", str(item.get("evidence_at", "")))
        if not match or not str(item.get("evidence", "")).strip():
            return True
        text = read(match.group(1))
        return text is None or not 1 <= int(match.group(2)) <= len(text.splitlines())

    for number, finding in enumerate(findings, 1):
        if not isinstance(finding, dict) or finding.get("severity") not in SEVERITIES:
            errors.append(f"finding {number}: severity must be one of {SEVERITIES}")
        elif bad_evidence(finding):
            errors.append(f"finding {number}: needs evidence and an existing evidence_at file:line")
        elif data.get("verdict") == "APPROVED":
            if finding["severity"] == "blocker":
                errors.append(f"finding {number}: a blocker cannot be APPROVED")
            elif finding["severity"] == "major" and not finding.get("justification"):
                errors.append(f"finding {number}: a major needs a justification to be APPROVED")

    seen = set()
    for item in requirements:
        if not isinstance(item, dict) or not item.get("id"):
            errors.append("every requirement needs an id")
            continue
        seen.add(item["id"])
        if data.get("verdict") == "APPROVED" and (item.get("met") is not True or bad_evidence(item)):
            errors.append(f"requirement {item['id']}: APPROVED needs met: true with evidence")
    missing = [name for name in required if name not in seen]
    if missing:
        errors.append(f"requirements not reviewed: {', '.join(missing)}")
    return errors


def _changed(root: Path, base: str, head: str) -> Optional[list[str]]:
    out = _git(root, "diff", "--name-only", "--no-renames", base, head)
    return None if out is None else out.split()


def _covers(root: Path, audited: str, head: str, phase: int) -> bool:
    """True if nothing but bookkeeping changed after the audited commit."""
    if _git(root, "merge-base", "--is-ancestor", audited, head) is None:
        return False
    files = _changed(root, audited, head)
    allowed = {
        artifact_path(phase, "AUDIT"),
        "sdd/artifacts/STATE_SNAPSHOT.yaml",
    }
    return files is not None and all(
        f in allowed or f.startswith(("sdd/verdicts/", "sdd/handoffs/")) for f in files
    )


def check_full_verdict(root: Path, read: Reader, state: dict, head: str) -> None:
    """A cross-family APPROVED verdict must cover `head`."""
    phase = state.get("current_phase")
    data = _load(read, f"sdd/verdicts/PHASE_{phase}.yaml")
    # Evidence is checked against the commit the auditor actually read.
    audited = str((data or {}).get("commit", ""))
    errors = verdict_errors(data, commit_reader(root, audited), acceptance_names(read, phase))
    if errors:
        raise GateError("invalid verdict: " + "; ".join(errors))
    if data["verdict"] != "APPROVED":
        raise GateError("external auditor verdict is REJECTED")
    builder = model_family(state.get("implementer"))
    if builder is None:
        raise GateError("implementer model is not recorded")
    if model_family(data["auditor_model"]) == builder:
        raise GateError(f"auditor and implementer are the same family ({builder})")
    if not _covers(root, audited, head, phase):
        raise GateError("verdict is stale: code changed after the audited commit")


def check_transition(root: Path, state: dict, to_state: str,
                     executor: Optional[str], approved_by: Optional[str]) -> None:
    """Conditions beyond the role table. Raises GateError."""
    from_state = state.get("current_state")
    phase = state.get("current_phase")
    read = disk_reader(root)

    if to_state == "DRAFT":
        return
    if to_state == "LOCKED":
        if not (approved_by or "").strip():
            raise GateError("locking the contract needs a human: --approved-by NAME")
        current = fingerprint(read, phase)
        if state.get("lock") and state["lock"] != current:
            raise GateError("contract differs from the locked one: run `sdd amend` first")
        return
    if from_state in ("LOCKED", "IMPLEMENTING", "AUDITING"):
        check_lock(read, state)
    if to_state == "AUDITING" and model_family(executor) is None:
        raise GateError("declare the implementer model: --executor (e.g. sonnet, gpt, gemini)")
    if to_state == "IMPLEMENTING" and from_state == "AUDITING":
        if state.get("rounds", 0) >= MAX_ROUNDS and not (approved_by or "").strip():
            raise GateError(f"{MAX_ROUNDS} rejected rounds: escalate to a human (--approved-by)")
    if to_state == "COMPLETED":
        audit = _load(read, artifact_path(phase, "AUDIT"))
        if not audit or audit.get("verdict") != "APPROVED":
            raise GateError("PHASE audit verdict is not APPROVED")
        head = (_git(root, "rev-parse", "HEAD") or "").strip()
        dirty = _git(root, "status", "--porcelain", "--untracked-files=all")
        if not head or dirty is None:
            raise GateError("COMPLETED needs a git repository with a commit")
        bookkeeping = ("sdd/verdicts/", "sdd/handoffs/", "sdd/artifacts/STATE_SNAPSHOT.yaml",
                       artifact_path(phase, "AUDIT"), ".sdd-metrics/", ".sdd-role")
        loose = [line[3:] for line in dirty.splitlines() if not line[3:].startswith(bookkeeping)]
        if loose:
            raise GateError(f"uncommitted changes were not audited: {', '.join(loose[:5])}")
        audited = str(audit.get("commit") or "")
        if not audited or not _covers(root, audited, head, phase):
            raise GateError("sdd audit is stale: run it again on the current commit")
        check_full_verdict(root, read, state, head)


def check_push(root: Path, base: str, head: str) -> str:
    """May `base..head` enter a protected branch? Returns why, or raises GateError."""
    read = commit_reader(root, head)
    state = _load(read, "sdd/artifacts/STATE_SNAPSHOT.yaml")
    if state is None:
        raise GateError("STATE_SNAPSHOT.yaml is missing or unreadable")
    check_lock(read, state)
    files = _changed(root, base, head)
    if files is None:
        raise GateError("cannot compute the changes being pushed (fetch first)")
    if all(f.startswith(("sdd/verdicts/", "sdd/handoffs/")) for f in files):
        return "bookkeeping only"

    try:
        check_full_verdict(root, read, state, head)
        return "approved by external auditor"
    except GateError as full_error:
        current = state.get("current_state")
        if current in ("DRAFT", "REFINED") and all(
            f.startswith(("sdd/artifacts/", "sdd/handoffs/")) for f in files
        ):
            return "contract drafting only"
        data = _load(read, "sdd/verdicts/LIGHT.yaml")
        if current in ("LOCKED", "IMPLEMENTING", "AUDITING") or data is None:
            raise full_error
        touched = [f for f in files if f.startswith(PROTECTED_PATHS)]
        if touched:
            raise GateError(f"light review cannot cover protected paths: {', '.join(touched[:5])}")
        audited = str(data.get("commit", ""))
        errors = verdict_errors(data, commit_reader(root, audited), [])
        if errors or data.get("verdict") != "APPROVED" or data.get("tier") != "light":
            raise GateError("light review is not APPROVED: " + "; ".join(errors))
        if not _covers(root, audited, head, state.get("current_phase")):
            raise GateError("light review is stale: code changed after the reviewed commit")
        return "approved by light review"
