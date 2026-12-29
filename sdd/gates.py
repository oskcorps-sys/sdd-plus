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
from xml.etree import ElementTree  # nosec B405

import yaml

MAX_ROUNDS = 3
SEVERITIES = ("blocker", "major", "minor")
PROTECTED_BRANCHES = ("refs/heads/main", "refs/heads/master")
STATE_PATH = "sdd/artifacts/STATE_SNAPSHOT.yaml"
OPEN_STATES = ("LOCKED", "IMPLEMENTING", "AUDITING")
# A light review covers only these, unless AGENTS.yaml sets light_review.paths.
LIGHT_PATHS = ("src/", "tests/", "docs/", "README.md", "CHANGELOG.md")
# ...and never these, whatever AGENTS.yaml says.
LIGHT_NEVER = ("sdd/", ".github/", "AGENTS.yaml", "pyproject.toml", "docs/GATES.md")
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
    "xai": ("grok", "xai"),
    "moonshot": ("kimi",),
    "zhipu": ("glm",),
    "human": ("human",),
}

Reader = Callable[[str], Optional[str]]


class GateError(ValueError):
    """A hard gate refused the action."""


def model_family(name: Optional[str], extra: Optional[dict] = None) -> Optional[str]:
    """Family of a model name, or None if unknown or ambiguous.

    `extra` adds families; it cannot move a built-in name to another family.
    """
    tokens = [t for t in re.split(r"[^a-z]+", (name or "").lower()) if t]
    found = {f for f, keys in MODEL_FAMILIES.items() for t in tokens if t in keys}
    for family, keys in (extra or {}).items():
        if any(t in [str(k).lower() for k in keys or []] for t in tokens):
            found.add(str(family).lower())
    return found.pop() if len(found) == 1 else None


def extra_families(read: "Reader") -> dict:
    """`model_families` in AGENTS.yaml: a new vendor needs no code change."""
    extra = (_load(read, "AGENTS.yaml") or {}).get("model_families")
    if not isinstance(extra, dict):
        return {}
    return {k: v for k, v in extra.items() if isinstance(v, list)}


def disk_reader(root: Path) -> Reader:
    def read(path: str) -> Optional[str]:
        target = root / path
        usable = target.is_file() and not target.is_symlink()
        return target.read_text(encoding="utf-8") if usable else None
    return read


def _git(root: Path, *args: str) -> Optional[str]:
    result = subprocess.run(
        ["git", "-C", str(root), *args], capture_output=True, text=True, encoding="utf-8"
    )
    return result.stdout if result.returncode == 0 else None


def commit_reader(root: Path, sha: str) -> Reader:
    # A SHA comes from a file an agent wrote: never let it be read as a git option.
    if not sha or sha.startswith("-"):
        return lambda path: None

    def read(path: str) -> Optional[str]:
        # 120000 is a symbolic link: its content is a path, not a document.
        if (_git(root, "ls-tree", sha, "--", f":(literal){path}") or "").startswith("120000"):
            return None
        return _git(root, "show", f"{sha}:{path}")
    return read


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
    """Every acceptance name, criteria included. Raises GateError on a bad contract."""
    contract = _load(read, artifact_path(phase, "CONTRACT")) or {}
    functional, criteria = split_acceptance(contract)
    return functional + criteria


def split_acceptance(contract: dict) -> tuple[list[str], list[str]]:
    """(tests that must run, declared criteria). Raises GateError if any entry is unusable."""
    entries = contract.get("acceptance_tests")
    if not isinstance(entries, list) or not entries:
        raise GateError("CONTRACT has no acceptance_tests")
    functional: list[str] = []
    criteria: list[str] = []
    for number, entry in enumerate(entries, 1):
        name = entry.get("name") if isinstance(entry, dict) else None
        if not isinstance(name, str) or not name.strip():
            raise GateError(f"acceptance_tests entry {number} has no name")
        if name in functional + criteria:
            raise GateError(f"acceptance test {name} is listed twice")
        (criteria if entry.get("kind") == "criterion" else functional).append(name)
    if not functional:
        raise GateError("CONTRACT needs at least one acceptance test that runs")
    return functional, criteria


def passed_tests(junit: Path) -> set[str]:
    """Names of tests that ran and passed, from a pytest JUnit report."""
    text = junit.read_text(encoding="utf-8") if junit.is_file() else ""
    if not text or "<!DOCTYPE" in text or "<!ENTITY" in text:
        return set()
    try:
        # DTDs were refused above, so entity expansion is not possible.
        cases = ElementTree.fromstring(text).iter("testcase")  # nosec B314
    except ElementTree.ParseError:
        return set()
    passed, not_passed = set(), set()
    for case in cases:
        name = case.get("name", "").split("[")[0]
        kinds = {child.tag for child in case}
        (not_passed if kinds & {"failure", "error", "skipped"} else passed).add(name)
    # One skipped or failed parameter means the test as a whole did not pass.
    return passed - not_passed


def _text(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def verdict_errors(data: Optional[dict], read: Reader, required: list[str],
                   extra: Optional[dict] = None) -> list[str]:
    """Why this verdict file cannot be trusted. Empty list means well formed."""
    if data is None:
        return ["verdict file is missing or not a YAML mapping"]
    errors = []
    if not re.fullmatch(r"[0-9a-f]{40}", str(data.get("commit", ""))):
        errors.append("commit must be a full 40-character SHA")
    if model_family(data.get("auditor_model"), extra) is None:
        errors.append("auditor_model is missing or of unknown family "
                      "(register it under model_families in AGENTS.yaml)")
    if data.get("verdict") not in ("APPROVED", "REJECTED"):
        errors.append("verdict must be APPROVED or REJECTED")
    findings = data.get("findings")
    requirements = data.get("requirements")
    if not isinstance(findings, list) or not isinstance(requirements, list):
        return errors + ["findings and requirements must be lists"]

    def bad_evidence(item: dict) -> bool:
        match = re.fullmatch(r"(.+):(\d+)", str(item.get("evidence_at", "")))
        if not match or not _text(item.get("evidence")):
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
            elif finding["severity"] == "major" and not _text(finding.get("justification")):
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
    out = _git(root, "diff", "--name-only", "--no-renames", "-z", base, head)
    return None if out is None else [f for f in out.split("\0") if f]


def is_bookkeeping(path: str, read: Reader) -> bool:
    """A verdict or handoff document. Deleting one, or anything else there, is not."""
    text = read(path)
    if text is None:
        return False
    if path == "sdd/verdicts/.gitkeep":
        return not text
    if re.fullmatch(r"sdd/verdicts/[A-Za-z0-9_]+\.yaml", path):
        data = _load(read, path) or {}
        return (data.get("verdict") in ("APPROVED", "REJECTED") and _text(data.get("auditor_model"))
                and isinstance(data.get("findings"), list)
                and re.fullmatch(r"[0-9a-f]{40}", str(data.get("commit", ""))) is not None)
    return re.fullmatch(r"sdd/handoffs/[A-Za-z0-9_-]+\.(md|txt)", path) is not None


def _covers(root: Path, audited: str, head: str, phase: int) -> bool:
    """True if nothing but bookkeeping changed after the audited commit."""
    if not re.fullmatch(r"[0-9a-f]{7,64}", audited):
        return False
    if _git(root, "merge-base", "--is-ancestor", audited, head) is None:
        return False
    files = _changed(root, audited, head)
    read = commit_reader(root, head)
    allowed = {artifact_path(phase, "AUDIT"), STATE_PATH}
    return files is not None and all(f in allowed or is_bookkeeping(f, read) for f in files)


def check_audit(root: Path, read: Reader, phase: int, head: str) -> None:
    """`sdd audit` must have approved this code."""
    audit = _load(read, artifact_path(phase, "AUDIT"))
    if not audit or audit.get("verdict") != "APPROVED":
        raise GateError("PHASE audit verdict is not APPROVED")
    audited = str(audit.get("commit") or "")
    if not audited or not _covers(root, audited, head, phase):
        raise GateError("sdd audit is stale: run it again on the current commit")


def check_full_verdict(root: Path, read: Reader, state: dict, head: str,
                       extra: Optional[dict] = None) -> None:
    """A cross-family APPROVED verdict must cover `head`."""
    phase = state.get("current_phase")
    data = _load(read, f"sdd/verdicts/PHASE_{phase}.yaml")
    # Evidence is checked against the commit the auditor actually read.
    audited = str((data or {}).get("commit", ""))
    errors = verdict_errors(data, commit_reader(root, audited), acceptance_names(read, phase), extra)
    if errors:
        raise GateError("invalid verdict: " + "; ".join(errors))
    if data["verdict"] != "APPROVED":
        raise GateError("external auditor verdict is REJECTED")
    builder = model_family(state.get("implementer"), extra)
    if builder is None:
        raise GateError("implementer model is not recorded")
    if model_family(data["auditor_model"], extra) == builder:
        raise GateError(f"auditor and implementer are the same family ({builder})")
    if not _covers(root, audited, head, phase):
        raise GateError("verdict is stale: code changed after the audited commit")


def rejected_commit(root: Path, read: Reader, state: dict) -> Optional[str]:
    """Commit rejected by a well-formed verdict from another family, current or not."""
    data = _load(read, f"sdd/verdicts/PHASE_{state.get('current_phase')}.yaml")
    if not data or data.get("verdict") != "REJECTED":
        return None
    extra = extra_families(read)
    audited = str(data.get("commit", ""))
    if verdict_errors(data, commit_reader(root, audited), [], extra):
        return None
    if model_family(data["auditor_model"], extra) == model_family(state.get("implementer"), extra):
        return None
    return audited


def _check_return_to_builder(root: Path, read: Reader, state: dict) -> None:
    """AUDITING -> IMPLEMENTING needs a real rejection; from the third on, a human."""
    phase = state.get("current_phase")
    counted = state.get("rejections") or []
    rejected = rejected_commit(root, read, state)
    is_new = rejected is not None and rejected not in counted
    # Counted even if a later commit made it stale: a trivial commit must not reset the limit.
    if len(counted) + is_new >= MAX_ROUNDS:
        raise GateError(f"{MAX_ROUNDS} rejected rounds: escalate to a human (--approved-by)")
    if is_new and _covers(root, rejected, "HEAD", phase):
        return
    audit = _load(read, artifact_path(phase, "AUDIT")) or {}
    if audit.get("verdict") == "REJECTED" and _covers(
            root, str(audit.get("commit") or ""), "HEAD", phase):
        return
    raise GateError("nothing rejected this code: needs a REJECTED audit or verdict, or --approved-by")


def check_transition(root: Path, state: dict, to_state: str,
                     executor: Optional[str], approved_by: Optional[str]) -> None:
    """Conditions beyond the role table. Raises GateError."""
    from_state = state.get("current_state")
    phase = state.get("current_phase")
    read = disk_reader(root)
    human = bool((approved_by or "").strip())

    if to_state == "DRAFT":
        return
    if to_state == "LOCKED":
        if not human:
            raise GateError("locking the contract needs a human: --approved-by NAME")
        current = fingerprint(read, phase)
        acceptance_names(read, phase)
        if state.get("lock") and state["lock"] != current:
            raise GateError("contract differs from the locked one: run `sdd amend` first")
        return
    if from_state in OPEN_STATES:
        check_lock(read, state)
    if to_state == "AUDITING" and model_family(executor, extra_families(read)) is None:
        raise GateError("declare the implementer model: --executor (e.g. sonnet, gpt, gemini)")
    if to_state == "IMPLEMENTING" and from_state == "AUDITING" and not human:
        _check_return_to_builder(root, read, state)
    if to_state == "COMPLETED":
        head = (_git(root, "rev-parse", "HEAD") or "").strip()
        dirty = _git(root, "status", "--porcelain", "-z", "--no-renames", "--untracked-files=all")
        if not head or dirty is None:
            raise GateError("COMPLETED needs a git repository with a commit")
        allowed = (STATE_PATH, artifact_path(phase, "AUDIT"), ".sdd-role")
        loose = [f for f in (entry[3:] for entry in dirty.split("\0") if entry)
                 if f not in allowed and not f.startswith(".sdd-metrics/")
                 and not is_bookkeeping(f, read)]
        if loose:
            raise GateError(f"uncommitted changes were not audited: {', '.join(loose[:5])}")
        check_audit(root, read, phase, head)
        check_full_verdict(root, read, state, head, extra_families(read))


def _check_verdict_commits(root: Path, base: str, head: str) -> None:
    """The auditor writes no code: a commit with a verdict holds nothing else.

    Merges count too: `-c` lists what a merge wrote itself, in neither of its parents.
    """
    span = head if base == EMPTY_TREE else f"{base}..{head}"
    commits = _git(root, "rev-list", span)
    if commits is None:
        raise GateError("cannot list the commits being pushed")
    for sha in commits.split():
        listing = _git(root, "diff-tree", "--root", "--no-commit-id", "--name-only", "--no-renames",
                       "-r", "-c", "-z", sha)
        if listing is None:
            raise GateError(f"cannot read commit {sha[:7]}")
        files = [f for f in listing.split("\0") if f]
        if not any(re.fullmatch(r"sdd/verdicts/.+\.yaml", f) for f in files):
            continue
        read = commit_reader(root, sha)
        extra = [f for f in files if not is_bookkeeping(f, read) and f != STATE_PATH
                 and not re.fullmatch(r"sdd/artifacts/PHASE_\d+_AUDIT\.yaml", f)]
        if extra:
            raise GateError(f"commit {sha[:7]} mixes a verdict with code: {', '.join(extra[:5])}")


def _new_amendments(state: dict, before: dict) -> list[dict]:
    """Amendments added since the protected branch. The history there is append-only."""
    old, new = before.get("amendments") or [], state.get("amendments") or []
    if not isinstance(new, list) or new[:len(old)] != old:
        raise GateError("the amendment history of the protected branch was altered")
    added = new[len(old):]
    for entry in added:
        if not isinstance(entry, dict) or not all(
                _text(entry.get(key)) for key in ("approved_by", "reason", "at")):
            raise GateError("invalid amendment: needs approved_by, reason and at (use `sdd amend`)")
        if entry.get("phase") != state.get("current_phase"):
            raise GateError("invalid amendment: it belongs to another phase")
    if added and added[0].get("previous_lock") != before.get("lock"):
        raise GateError("invalid amendment: previous_lock is not the approved contract")
    return added


def _check_completed_kept(state: dict, before: dict, closed: set) -> None:
    """completed_phases only grows: nothing listed, or just closed, can disappear."""
    required = set(before.get("completed_phases") or []) | closed
    lost = required - set(state.get("completed_phases") or [])
    if lost:
        raise GateError(f"completed_phases cannot lose phases: {', '.join(map(str, sorted(lost)))}")


def _check_contract_push(read: Reader, state: dict, before: dict) -> str:
    phase = state.get("current_phase")
    check_lock(read, state)
    if state["current_state"] == "LOCKED":
        acceptance_names(read, phase)
        if not _text(state.get("locked_by")):
            raise GateError("LOCKED without locked_by: use `sdd transition LOCKED --approved-by`")
    added = _new_amendments(state, before)
    if before:
        closed = before.get("current_state") == "COMPLETED"
        old_phase = before.get("current_phase")
        done = set(before.get("completed_phases") or []) | ({old_phase} if closed else set())
        if set(state.get("completed_phases") or []) - done:
            raise GateError("a contract change cannot mark phases as completed")
        _check_completed_kept(state, before, done if closed else set())
        if phase != old_phase:
            if not closed:
                raise GateError(f"phase {old_phase} is still open on the protected branch")
            if phase in done:
                raise GateError(f"phase {phase} is already completed")
        elif closed or before.get("lock"):
            same = state.get("lock") == before.get("lock") and not closed
            if not same and not added:
                raise GateError("the approved contract changed without `sdd amend`")
    return "contract change: a human must approve it"


def _matches(path: str, entries) -> bool:
    """Entries ending in `/` are folders; anything else is one exact file."""
    return any(path.startswith(e) if e.endswith("/") else path == e for e in map(str, entries))


def _check_light(root: Path, read: Reader, trusted: Reader, before: dict,
                 files: list[str], head: str) -> None:
    if before.get("current_state") != "COMPLETED":
        raise GateError("a phase is open: light review does not apply")
    config = (_load(trusted, "AGENTS.yaml") or {}).get("light_review") or {}
    paths = config.get("paths")
    if paths is None:  # an empty list turns light review off
        paths = LIGHT_PATHS
    outside = [
        f for f in files if not is_bookkeeping(f, read)
        and (not _matches(f, paths) or _matches(f, LIGHT_NEVER) or f.startswith("sdd/")
             # pytest runs these on its own, before any test.
             or f.endswith("conftest.py") or (f.startswith("tests/") and f.endswith("__init__.py")))
    ]
    if outside:
        raise GateError(f"light review cannot cover protected paths: {', '.join(outside[:5])}")
    data = _load(read, "sdd/verdicts/LIGHT.yaml")
    audited = str((data or {}).get("commit", ""))
    errors = verdict_errors(data, commit_reader(root, audited), [], extra_families(trusted))
    if data and not data.get("requirements"):
        errors.append("list what was checked under requirements")
    if errors or data.get("verdict") != "APPROVED" or data.get("tier") != "light":
        raise GateError("light review is not APPROVED: " + "; ".join(errors))
    if not _covers(root, audited, head, before.get("current_phase")):
        raise GateError("light review is stale: code changed after the reviewed commit")


def _check_phase_push(root: Path, read: Reader, trusted: Reader, state: dict, before: dict,
                      head: str, passed: Optional[set[str]]) -> None:
    """Code of an open phase, judged against the contract on the protected branch."""
    phase = state.get("current_phase")
    if before.get("current_state") not in OPEN_STATES or before.get("current_phase") != phase \
            or not before.get("lock"):
        raise GateError(f"the protected branch has no approved contract open for phase {phase}: "
                        "merge SPEC, CONTRACT and the LOCKED state first")
    if state.get("lock") != before["lock"] or fingerprint(read, phase) != before["lock"]:
        raise GateError("the contract differs from the one approved on the protected branch")
    if state.get("current_state") not in ("AUDITING", "COMPLETED"):
        raise GateError("the phase has not been audited")
    if _new_amendments(state, before):
        raise GateError("an amendment needs its own contract change, without code")
    if set(state.get("completed_phases") or []) - set(before.get("completed_phases") or []) - {phase}:
        raise GateError("completed_phases lists a phase that was never audited")
    _check_completed_kept(state, before, set())
    check_audit(root, read, phase, head)
    check_full_verdict(root, read, state, head, extra_families(trusted))
    if passed is not None:
        functional, _ = split_acceptance(_load(read, artifact_path(phase, "CONTRACT")) or {})
        missing = [name for name in functional if name not in passed]
        if missing:
            raise GateError(f"acceptance tests did not pass in CI: {', '.join(missing[:5])}")


def check_push(root: Path, base: str, head: str, passed: Optional[set[str]] = None) -> str:
    """May `base..head` enter a protected branch? Returns why, or raises GateError.

    `base` is already on the protected branch, so it is the source of truth: the approved
    contract, the model registry and the light paths are read from there, never from `head`.
    `passed` holds the tests that passed in CI; without it that check is skipped.
    """
    if base != EMPTY_TREE and _git(root, "merge-base", "--is-ancestor", base, head) is None:
        raise GateError("the branch is behind the protected branch: update it and audit again")
    read, trusted = commit_reader(root, head), commit_reader(root, base)
    state = _load(read, STATE_PATH)
    if state is None:
        raise GateError("STATE_SNAPSHOT.yaml is missing or unreadable")
    before = _load(trusted, STATE_PATH) or {}
    files = _changed(root, base, head)
    if files is None:
        raise GateError("cannot compute the changes being pushed (fetch first)")
    _check_verdict_commits(root, base, head)
    code = [f for f in files if not is_bookkeeping(f, read)]
    if not code:
        return "bookkeeping only"

    phase = state.get("current_phase")
    contract = {artifact_path(phase, "SPEC"), artifact_path(phase, "CONTRACT"), STATE_PATH}
    if set(code) <= contract and state.get("current_state") in ("DRAFT", "REFINED", "LOCKED"):
        return _check_contract_push(read, state, before)
    if STATE_PATH not in files and before.get("current_state") not in OPEN_STATES:
        _check_light(root, read, trusted, before, files, head)
        return "approved by light review"
    _check_phase_push(root, read, trusted, state, before, head, passed)
    return "approved by external auditor"
