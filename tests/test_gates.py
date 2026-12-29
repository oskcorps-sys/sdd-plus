"""Hard gates, exercised against real git repositories."""

import subprocess
import sys
import tomllib
from pathlib import Path

import pytest
import yaml
from typer.testing import CliRunner

import sdd
from sdd import gates
from sdd.cli.main import app
from sdd.enforcement import install_hook
from sdd.state_machine.machine import StateMachine

SPEC = "sdd/artifacts/PHASE_1_SPEC.yaml"
CONTRACT = "sdd/artifacts/PHASE_1_CONTRACT.yaml"
AUDIT = "sdd/artifacts/PHASE_1_AUDIT.yaml"
STATE = "sdd/artifacts/STATE_SNAPSHOT.yaml"
VERDICT = "sdd/verdicts/PHASE_1.yaml"


def git(root, *args):
    return subprocess.run(["git", "-C", str(root), *args], check=True,
                          capture_output=True, text=True).stdout.strip()


def write(root, path, content):
    target = root / path
    target.parent.mkdir(parents=True, exist_ok=True)
    if not isinstance(content, str):
        content = yaml.safe_dump(content, sort_keys=False)
    target.write_text(content, encoding="utf-8")


def commit(root, message="c"):
    git(root, "add", "-A")
    git(root, "commit", "-qm", message, "--allow-empty")
    return git(root, "rev-parse", "HEAD")


@pytest.fixture
def project(tmp_path):
    git(tmp_path, "init", "-q")
    git(tmp_path, "config", "user.email", "t@t.dev")
    git(tmp_path, "config", "user.name", "t")
    write(tmp_path, SPEC, {"scope": {"included": []}})
    write(tmp_path, CONTRACT, {"acceptance_tests": [{"name": "test_adds"}]})
    write(tmp_path, STATE, {"phase": 1, "created_at": "2026-01-01T00:00:00Z", "current_phase": 1,
                            "current_state": "REFINED", "completed_phases": []})
    write(tmp_path, "src/app.py", "def add(a, b):\n    return a + b\n")
    commit(tmp_path, "base")
    return tmp_path


@pytest.fixture
def closed(project):
    """A project whose last phase is COMPLETED: the only place for a light review."""
    write(project, STATE, {"phase": 1, "created_at": "2026-01-01T00:00:00Z", "current_phase": 1,
                           "current_state": "COMPLETED", "completed_phases": [1]})
    commit(project, "closed")
    return project


def machine(root):
    return StateMachine(str(root / STATE), agents_yaml_path=str(root / "AGENTS.yaml"))


def approve_contract(root):
    """What the protected branch holds once the human merged the contract."""
    machine(root).transition("LOCKED", "auditor", approved_by="Oscar")
    return commit(root, "contract")


def build(root, builder="sonnet"):
    """Contract approved, then IMPLEMENTING -> AUDITING. Returns the code commit."""
    approve_contract(root)
    m = machine(root)
    m.transition("IMPLEMENTING", "implementer")
    write(root, "src/app.py", "def add(a, b):\n    return b + a\n")
    m.transition("AUDITING", "implementer", executor=builder)
    return commit(root, "build")


def contract_commit(root):
    return git(root, "log", "--format=%H", "--grep=^contract$", "-1")


def verdict(sha, auditor="gpt-5", result="APPROVED", **extra):
    proof = {"evidence": "returns the sum", "evidence_at": "src/app.py:2"}
    data = {"commit": sha, "auditor_model": auditor, "tier": "full", "verdict": result,
            "requirements": [{"id": "test_adds", "met": True, **proof}], "findings": []}
    data.update(extra)
    return data


def approve(root, sha, **kwargs):
    write(root, AUDIT, {"verdict": "APPROVED", "commit": sha})
    write(root, VERDICT, verdict(sha, **kwargs))
    return commit(root, "verdict")


@pytest.mark.parametrize("name,family", [
    ("claude-code", "anthropic"), ("Sonnet 5.6", "anthropic"), ("ChatGPT Astra", "openai"),
    ("codex", "openai"), ("gemini-3", "google"), ("antigravity", None),
    ("claude-gpt", None), ("", None), (None, None),
])
def test_model_family(name, family):
    assert gates.model_family(name) == family


def test_lock_needs_a_human(project):
    with pytest.raises(gates.GateError, match="approved-by"):
        machine(project).transition("LOCKED", "auditor")


@pytest.mark.parametrize("path", [SPEC, CONTRACT])
def test_locked_contract_cannot_change(project, path):
    m = machine(project)
    m.transition("LOCKED", "auditor", approved_by="Oscar")
    write(project, path, {"acceptance_tests": [{"name": "test_easier"}]})
    with pytest.raises(gates.GateError, match="changed"):
        m.transition("IMPLEMENTING", "implementer")


def test_reset_to_draft_does_not_unlock_but_amend_does(project):
    m = machine(project)
    m.transition("LOCKED", "auditor", approved_by="Oscar")
    m.transition("DRAFT", "auditor")
    write(project, CONTRACT, {"acceptance_tests": [{"name": "test_new"}]})
    m.transition("REFINED", "auditor")
    with pytest.raises(gates.GateError, match="amend"):
        m.transition("LOCKED", "auditor", approved_by="Oscar")
    m.amend("Oscar", "requirement was wrong")
    m.transition("REFINED", "auditor")
    m.transition("LOCKED", "auditor", approved_by="Oscar")
    assert m.get_state()["current_state"] == "LOCKED"


def test_completed_needs_cross_family_verdict(project):
    sha = build(project)
    write(project, AUDIT, {"verdict": "APPROVED", "commit": sha})
    with pytest.raises(gates.GateError, match="invalid verdict"):
        machine(project).transition("COMPLETED", "auditor")
    approve(project, sha)
    machine(project).transition("COMPLETED", "auditor")
    state = machine(project).get_state()
    assert state["current_state"] == "COMPLETED"
    assert 1 in state["completed_phases"]


@pytest.mark.parametrize("kwargs,message", [
    ({"auditor": "opus"}, "same family"),
    ({"result": "REJECTED"}, "REJECTED"),
    ({"requirements": []}, "not reviewed"),
    ({"findings": [{"severity": "blocker", "evidence": "x", "evidence_at": "src/app.py:1"}]},
     "blocker"),
    ({"findings": [{"severity": "major", "evidence": "x", "evidence_at": "src/app.py:1"}]},
     "justification"),
    ({"findings": [{"severity": "minor", "evidence": "x", "evidence_at": "src/app.py:99"}]},
     "evidence"),
    ({"requirements": [{"id": "test_adds", "met": True, "evidence": "trust me",
                        "evidence_at": "nope.py:1"}]}, "evidence"),
])
def test_bad_verdicts_block(project, kwargs, message):
    approve(project, build(project), **kwargs)
    with pytest.raises(gates.GateError, match=message):
        machine(project).transition("COMPLETED", "auditor")


def test_code_after_the_audit_makes_it_stale(project):
    approve(project, build(project))
    write(project, "src/app.py", "def add(a, b):\n    return 0\n")
    with pytest.raises(gates.GateError, match="uncommitted"):
        machine(project).transition("COMPLETED", "auditor")
    commit(project, "sneaky")
    with pytest.raises(gates.GateError, match="stale"):
        machine(project).transition("COMPLETED", "auditor")


def saved_state(root):
    return yaml.safe_load((root / STATE).read_text(encoding="utf-8"))


def reject(root, sha):
    finding = {"severity": "blocker", "evidence": "x", "evidence_at": "src/app.py:1"}
    write(root, VERDICT, verdict(sha, result="REJECTED", findings=[finding]))
    commit(root, "verdict")


def test_third_rejection_escalates(project):
    sha = build(project)
    for round_number in range(1, gates.MAX_ROUNDS):
        reject(project, sha)
        machine(project).transition("IMPLEMENTING", "auditor")
        assert len(saved_state(project)["rejections"]) == round_number
        write(project, "src/app.py", f"def add(a, b):\n    return a + b  # {round_number}\n")
        machine(project).transition("AUDITING", "implementer", executor="sonnet")
        sha = commit(project, "fix")
    reject(project, sha)
    with pytest.raises(gates.GateError, match="escalate"):
        machine(project).transition("IMPLEMENTING", "auditor")
    machine(project).transition("IMPLEMENTING", "auditor", approved_by="Oscar")


def test_going_back_needs_a_rejection(project):
    sha = build(project)
    with pytest.raises(gates.GateError, match="nothing rejected"):
        machine(project).transition("IMPLEMENTING", "auditor")
    write(project, AUDIT, {"verdict": "REJECTED", "commit": sha})
    machine(project).transition("IMPLEMENTING", "auditor")
    assert not saved_state(project).get("rejections")


def test_push_needs_audit_and_verdict(project):
    sha = build(project)
    base = contract_commit(project)
    with pytest.raises(gates.GateError, match="audit"):
        gates.check_push(project, base, sha)
    head = approve(project, sha)
    assert gates.check_push(project, base, head) == "approved by external auditor"
    assert gates.check_push(project, base, head, {"test_adds"}) == "approved by external auditor"
    with pytest.raises(gates.GateError, match="did not pass in CI"):
        gates.check_push(project, base, head, set())


def test_push_without_automatic_audit_is_blocked(project):
    sha = build(project)
    write(project, VERDICT, verdict(sha))
    with pytest.raises(gates.GateError, match="audit verdict"):
        gates.check_push(project, contract_commit(project), commit(project))


def test_code_needs_a_contract_already_on_the_protected_branch(project):
    base = git(project, "rev-parse", "HEAD")
    head = approve(project, build(project))
    with pytest.raises(gates.GateError, match="no approved contract"):
        gates.check_push(project, base, head)


def test_contract_and_fingerprint_changed_together_are_blocked(project):
    build(project)
    base = contract_commit(project)
    write(project, CONTRACT, {"acceptance_tests": [{"name": "test_easier"}]})
    state = yaml.safe_load((project / STATE).read_text())
    state["lock"] = gates.fingerprint(gates.disk_reader(project), 1)
    write(project, STATE, state)
    sha = commit(project, "sneaky")
    easier = [{"id": "test_easier", "met": True, "evidence": "x", "evidence_at": "src/app.py:2"}]
    head = approve(project, sha, requirements=easier)
    with pytest.raises(gates.GateError, match="differs from the one approved"):
        gates.check_push(project, base, head)


def test_contract_push_waits_for_the_human(project):
    base = git(project, "rev-parse", "HEAD")
    assert "human" in gates.check_push(project, base, approve_contract(project))


def test_unlocking_by_editing_the_state_is_blocked_but_amend_passes(project):
    base = approve_contract(project)
    original = (project / STATE).read_text()
    state = yaml.safe_load(original)
    state.update(lock=None, current_state="DRAFT")
    write(project, STATE, state)
    write(project, CONTRACT, {"acceptance_tests": [{"name": "test_easier"}]})
    with pytest.raises(gates.GateError, match="without `sdd amend`"):
        gates.check_push(project, base, commit(project))
    write(project, STATE, original)
    machine(project).amend("Oscar", "wrong requirement")
    assert "human" in gates.check_push(project, base, commit(project))


def light(root, sha, **kwargs):
    checked = [{"id": "still adds", "met": True, "evidence": "x", "evidence_at": "src/app.py:1"}]
    data = verdict(sha, auditor="opus", tier="light", requirements=checked)
    data.update(kwargs)
    write(root, "sdd/verdicts/LIGHT.yaml", data)
    return commit(root, "light")


def test_light_review(closed):
    base = git(closed, "rev-parse", "HEAD")
    write(closed, "src/app.py", "def add(a, b):\n    return b + a\n")
    sha = commit(closed)
    with pytest.raises(gates.GateError, match="requirements"):
        gates.check_push(closed, base, light(closed, sha, requirements=[]))
    assert gates.check_push(closed, base, light(closed, sha)) == "approved by light review"


@pytest.mark.parametrize("path", [
    "pyproject.toml", "sdd/state-machine/STATE_MACHINE.yaml", "sdd/gates.py", "AGENTS.yaml",
    ".github/workflows/ci.yml", "tests/conftest.py", "docs/GATES.md", "setup.py",
    "sdd/verdicts/run.py", "sdd/handoffs/run.sh",
    "README.md.py", "CHANGELOG.md.sh", "tests/__init__.py", "tests/deep/__init__.py",
])
def test_light_review_never_covers_the_gates(closed, path):
    base = git(closed, "rev-parse", "HEAD")
    write(closed, path, "x: 1\n")
    with pytest.raises(gates.GateError, match="protected"):
        gates.check_push(closed, base, light(closed, commit(closed)))


def test_light_paths_come_from_the_protected_branch(closed):
    write(closed, "AGENTS.yaml", {"light_review": {"paths": ["docs/", "sdd/", "README.md"]}})
    base = commit(closed)
    # What the pull request says about itself does not count.
    write(closed, "AGENTS.yaml", {"light_review": {"paths": ["src/", "AGENTS.yaml"]}})
    write(closed, "src/app.py", "x = 1\n")
    with pytest.raises(gates.GateError, match="AGENTS.yaml, src/app.py"):
        gates.check_push(closed, base, light(closed, commit(closed)))
    git(closed, "reset", "-q", "--hard", base)
    write(closed, "sdd/gates.py", "x = 1\n")
    with pytest.raises(gates.GateError, match="sdd/gates.py"):
        gates.check_push(closed, base, light(closed, commit(closed)))


@pytest.mark.parametrize("state", ["DRAFT", "REFINED", "LOCKED", "IMPLEMENTING", "AUDITING"])
def test_no_light_review_while_a_phase_is_open(project, state):
    data = yaml.safe_load((project / STATE).read_text())
    write(project, STATE, {**data, "current_state": state,
                           "lock": gates.fingerprint(gates.disk_reader(project), 1)})
    base = commit(project)
    write(project, "src/app.py", "x = 1\n")
    with pytest.raises(gates.GateError):
        gates.check_push(project, base, light(project, commit(project)))


def test_symlink_is_not_bookkeeping(closed):
    base = git(closed, "rev-parse", "HEAD")
    (closed / "sdd/handoffs").mkdir(parents=True)
    (closed / "sdd/handoffs/note.md").symlink_to("../../src/app.py")
    with pytest.raises(gates.GateError):
        gates.check_push(closed, base, commit(closed))


def test_deleting_a_verdict_or_storing_other_yaml_is_not_bookkeeping(closed):
    write(closed, VERDICT, verdict(git(closed, "rev-parse", "HEAD")))
    base = commit(closed)
    (closed / VERDICT).unlink()
    with pytest.raises(gates.GateError, match="mixes|protected"):
        gates.check_push(closed, base, commit(closed))
    git(closed, "reset", "-q", "--hard", base)
    write(closed, "sdd/verdicts/note.yaml", {"any": "thing"})
    with pytest.raises(gates.GateError, match="mixes"):
        gates.check_push(closed, base, commit(closed))


def amended(root, change):
    """Contract and fingerprint replaced by hand, with `change` applied to the state."""
    write(root, CONTRACT, {"acceptance_tests": [{"name": "test_easier"}]})
    state = saved_state(root)
    state["lock"] = gates.fingerprint(gates.disk_reader(root), 1)
    state.update(change)
    write(root, STATE, state)
    return commit(root, "amended")


GOOD = {"phase": 1, "approved_by": "Oscar", "reason": "r", "at": "2026-01-01"}


@pytest.mark.parametrize("amendments", [
    None, "x", [{}], ["x"], [GOOD], [{**GOOD, "previous_lock": {"SPEC": "0"}}],
    [{**GOOD, "phase": 2}], [{**GOOD, "reason": " "}], {"a": 1},
])
def test_forged_amendments_do_not_unlock(project, amendments):
    base = approve_contract(project)
    with pytest.raises(gates.GateError, match="amend"):
        gates.check_push(project, base, amended(project, {"amendments": amendments}))


def test_amendment_history_is_append_only(project):
    approve_contract(project)
    machine(project).amend("Oscar", "first")
    machine(project).transition("REFINED", "auditor")
    machine(project).transition("LOCKED", "auditor", approved_by="Oscar")
    base = commit(project)
    previous = saved_state(project)["lock"]
    forged = [{**GOOD, "previous_lock": previous}, {**GOOD, "previous_lock": previous}]
    with pytest.raises(gates.GateError, match="history"):
        gates.check_push(project, base, amended(project, {"amendments": forged}))


def test_locked_needs_locked_by(project):
    base = git(project, "rev-parse", "HEAD")
    head = amended(project, {"current_state": "LOCKED"})
    with pytest.raises(gates.GateError, match="locked_by"):
        gates.check_push(project, base, head)


def open_phase_two(root, **change):
    write(root, SPEC.replace("1", "2"), {"scope": {"included": []}})
    write(root, CONTRACT.replace("1", "2"), {"acceptance_tests": [{"name": "test_two"}]})
    write(root, STATE, {**saved_state(root), "current_phase": 2, "current_state": "DRAFT",
                        "lock": None, **change})
    return commit(root, "phase 2")


def test_an_open_phase_cannot_be_abandoned(project):
    base = approve_contract(project)
    with pytest.raises(gates.GateError, match="still open"):
        gates.check_push(project, base, open_phase_two(project))


def test_next_phase_opens_after_completed(closed):
    base = git(closed, "rev-parse", "HEAD")
    with pytest.raises(gates.GateError, match="mark phases"):
        gates.check_push(closed, base, open_phase_two(closed, completed_phases=[1, 2]))
    git(closed, "reset", "-q", "--hard", base)
    assert "human" in gates.check_push(closed, base, open_phase_two(closed))


def finish(root):
    approve(root, build(root))
    machine(root).transition("COMPLETED", "auditor")
    return commit(root, "completed")


def test_a_completed_phase_takes_no_more_code(project):
    first = git(project, "rev-parse", "HEAD")
    base = finish(project)
    assert gates.check_push(project, contract_commit(project), base)
    with pytest.raises(gates.GateError):
        gates.check_push(project, first, base)
    write(project, "src/app.py", "x = 1\n\n")
    write(project, STATE, (project / STATE).read_text() + "touched: true\n")
    head = approve(project, commit(project, "more code"))
    with pytest.raises(gates.GateError, match="no approved contract open"):
        gates.check_push(project, base, head)


def test_reopening_a_completed_phase_needs_an_amendment(project):
    base = finish(project)
    write(project, STATE, {**saved_state(project), "current_state": "LOCKED"})
    with pytest.raises(gates.GateError, match="amend"):
        gates.check_push(project, base, commit(project))


@pytest.mark.parametrize("change", [{"lock": None}, {"completed_phases": [1, 2]}])
def test_completed_cannot_rewrite_the_state(project, change):
    finish(project)
    write(project, STATE, {**saved_state(project), **change})
    with pytest.raises(gates.GateError):
        gates.check_push(project, contract_commit(project), commit(project))


def test_branch_behind_the_protected_branch_is_blocked(project):
    sha = build(project)
    head = approve(project, sha)
    git(project, "checkout", "-q", "-b", "moved", contract_commit(project))
    write(project, "AGENTS.yaml", {"roles": {}})
    base = commit(project, "master moved")
    with pytest.raises(gates.GateError, match="behind"):
        gates.check_push(project, base, head)


def test_merge_that_mixes_verdict_and_code_is_blocked(project):
    sha = build(project)
    base = contract_commit(project)
    branch = git(project, "rev-parse", "--abbrev-ref", "HEAD")
    git(project, "checkout", "-q", "-b", "side", base)
    write(project, "docs/x.md", "x\n")
    commit(project, "side")
    git(project, "checkout", "-q", branch)
    git(project, "merge", "-q", "--no-commit", "--no-ff", "side")
    write(project, "src/app.py", "def add(a, b):\n    return 0\n")
    write(project, VERDICT, verdict(sha))
    head = approve(project, commit(project, "evil merge"))
    with pytest.raises(gates.GateError, match="mixes a verdict with code"):
        gates.check_push(project, base, head)


def test_ordinary_merge_is_accepted(project):
    build(project)
    base = contract_commit(project)
    branch = git(project, "rev-parse", "--abbrev-ref", "HEAD")
    git(project, "checkout", "-q", "-b", "side", base)
    write(project, "docs/x.md", "x\n")
    commit(project, "side")
    git(project, "checkout", "-q", branch)
    git(project, "merge", "-q", "--no-ff", "-m", "merge", "side")
    head = approve(project, git(project, "rev-parse", "HEAD"))
    assert gates.check_push(project, base, head) == "approved by external auditor"


def test_model_registry_comes_from_the_protected_branch(project):
    agents = yaml.safe_load(Path(__file__).parents[1].joinpath("AGENTS.yaml").read_text())
    write(project, "AGENTS.yaml", {**agents, "model_families": {"acme": ["roadrunner"]}})
    head = approve(project, build(project), auditor="roadrunner-1")
    base = contract_commit(project)
    assert gates.check_push(project, base, head)
    git(project, "checkout", "-q", "-b", "other", base + "~1")
    git(project, "rm", "-q", "--cached", "AGENTS.yaml", "--ignore-unmatch")
    (project / "AGENTS.yaml").unlink(missing_ok=True)
    build(project)
    base = git(project, "log", "--format=%H", "--grep=^contract$", "-1")
    write(project, "AGENTS.yaml", {"model_families": {"acme": ["roadrunner"]}})
    head = approve(project, commit(project, "own registry"), auditor="roadrunner-1")
    with pytest.raises(gates.GateError, match="unknown family"):
        gates.check_push(project, base, head)


@pytest.mark.parametrize("field", ["requirements", "findings"])
def test_null_evidence_is_no_evidence(project, field):
    item = {"id": "test_adds", "met": True, "severity": "minor", "evidence": None,
            "evidence_at": "src/app.py:1"}
    approve(project, build(project), **{field: [item]})
    with pytest.raises(gates.GateError, match="evidence"):
        machine(project).transition("COMPLETED", "auditor")


def test_trivial_commit_does_not_reset_the_limit(project):
    sha = build(project)
    write(project, STATE, {**saved_state(project), "rejections": ["a", "b"]})
    reject(project, sha)
    write(project, "src/app.py", "x = 1\n# trivial\n")
    write(project, AUDIT, {"verdict": "REJECTED", "commit": commit(project, "trivial")})
    with pytest.raises(gates.GateError, match="escalate"):
        machine(project).transition("IMPLEMENTING", "auditor")


def test_same_family_rejection_does_not_count(project):
    sha = build(project)
    finding = {"severity": "blocker", "evidence": "x", "evidence_at": "src/app.py:1"}
    write(project, VERDICT, verdict(sha, auditor="opus", result="REJECTED", findings=[finding]))
    with pytest.raises(gates.GateError, match="nothing rejected"):
        machine(project).transition("IMPLEMENTING", "auditor")


def test_staged_names_that_are_not_ascii(project, monkeypatch):
    agents = Path(__file__).parents[1].joinpath("AGENTS.yaml").read_text(encoding="utf-8")
    write(project, "AGENTS.yaml", agents)
    commit(project)
    args = ["check-patterns", "--staged", "--repo-root", str(project)]
    write(project, "sdd/artifacts/PHASE_1_SPEC_ñ.yaml", "a: 1\n")
    git(project, "add", "-A")
    monkeypatch.setenv("SDD_ROLE", "implementer")
    assert CliRunner().invoke(app, args).exit_code == 1
    git(project, "reset", "-q", "--hard")
    write(project, "sdd/verdicts/año.yaml", "a: 1\n")
    git(project, "add", "-A")
    monkeypatch.setenv("SDD_ROLE", "auditor")
    assert CliRunner().invoke(app, args).exit_code == 0


def test_staged_check_outside_git_blocks(tmp_path, monkeypatch):
    monkeypatch.setenv("SDD_ROLE", "implementer")
    args = ["check-patterns", "--staged", "--repo-root", str(tmp_path)]
    assert CliRunner().invoke(app, args).exit_code == 1


def test_whole_phase_with_the_real_audit(project, monkeypatch):
    """Nothing mocked: `sdd audit` runs pytest and coverage on a small project."""
    write(project, "sdd/__init__.py", "")
    write(project, "sdd/calc.py", "def add(a, b):\n    return a - b\n")
    write(project, "tests/test_calc.py",
          "from sdd.calc import add\n\n\ndef test_adds():\n    assert add(1, 2) == 3\n")
    write(project, ".gitignore", "__pycache__/\n.coverage\n.pytest_cache/\n.sdd-metrics/\n")
    base = approve_contract(project)
    monkeypatch.chdir(project)
    machine(project).transition("IMPLEMENTING", "implementer")
    machine(project).transition("AUDITING", "implementer", executor="sonnet")
    commit(project, "broken")
    audit = ["audit", "--role", "auditor"]
    assert CliRunner().invoke(app, audit + ["--phase", "2"]).exit_code == 1
    assert CliRunner().invoke(app, audit).exit_code == 1
    machine(project).transition("IMPLEMENTING", "auditor")
    # A different length: Python would reuse the bytecode of a same-size, same-second edit.
    write(project, "sdd/calc.py", "def add(a, b):\n    return a + b  # fixed\n")
    machine(project).transition("AUDITING", "implementer", executor="sonnet")
    sha = commit(project, "fixed")
    result = CliRunner().invoke(app, audit)
    assert result.exit_code == 0, result.output
    write(project, VERDICT, verdict(sha))
    commit(project, "verdict")
    machine(project).transition("COMPLETED", "auditor")
    head = commit(project, "completed")
    assert gates.check_push(project, base, head, {"test_adds"}) == "approved by external auditor"


def test_verdict_and_code_in_one_commit_are_blocked(project):
    sha = build(project)
    write(project, "src/extra.py", "x = 1\n")
    head = approve(project, sha)
    with pytest.raises(gates.GateError, match="mixes a verdict with code"):
        gates.check_push(project, contract_commit(project), head)


@pytest.mark.parametrize("entries,message", [
    ([], "no acceptance_tests"), (["loose text"], "no name"), ([{"kind": "criterion"}], "no name"),
    ([{"name": "a"}, {"name": "a"}], "twice"), ([{"name": "a", "kind": "criterion"}], "runs"),
])
def test_unusable_contract_cannot_be_locked(project, entries, message):
    write(project, CONTRACT, {"acceptance_tests": entries})
    with pytest.raises(gates.GateError, match=message):
        machine(project).transition("LOCKED", "auditor", approved_by="Oscar")


def test_passed_tests_reads_what_really_ran(tmp_path):
    (tmp_path / "tests" / "deep").mkdir(parents=True)
    (tmp_path / "tests" / "deep" / "test_x.py").write_text(
        "import pytest\ndef test_ok(): pass\ndef test_bad(): assert 0\n"
        "@pytest.mark.skip\ndef test_skipped(): pass\n"
        "@pytest.mark.parametrize('n', [1, 2])\ndef test_mixed(n): assert n == 1\n"
        "@pytest.mark.parametrize('n', [1, 2])\ndef test_half(n): n == 1 or pytest.skip()\n")
    report = tmp_path / "r.xml"
    subprocess.run([sys.executable, "-m", "pytest", "-q", f"--junitxml={report}", "tests"],
                   cwd=tmp_path, capture_output=True)
    assert gates.passed_tests(report) == {"test_ok"}
    report.write_text("<!DOCTYPE x><testsuite><testcase name='test_ok'/></testsuite>")
    assert gates.passed_tests(report) == set()
    assert gates.passed_tests(tmp_path / "absent.xml") == set()


def test_new_vendor_needs_only_configuration(project):
    assert gates.model_family("Grok 4.7") == "xai"
    assert gates.model_family("roadrunner-1") is None
    assert gates.model_family("roadrunner-1", {"acme": ["roadrunner"]}) == "acme"
    assert gates.model_family("claude", {"acme": ["claude"]}) is None
    write(project, "AGENTS.yaml", {
        **yaml.safe_load(Path(__file__).parents[1].joinpath("AGENTS.yaml").read_text()),
        "model_families": {"acme": ["roadrunner"]}})
    commit(project)
    approve(project, build(project), auditor="roadrunner-1")
    machine(project).transition("COMPLETED", "auditor")


def test_commit_field_is_never_a_git_option(project):
    target = project / "pwned"
    assert gates.commit_reader(project, f"--output={target}")("x") is None
    assert not gates._covers(project, f"--output={target}", "HEAD", 1)
    assert not list(project.glob("pwned*"))


def test_file_names_with_spaces(project):
    base = git(project, "rev-parse", "HEAD")
    write(project, "src/my file ñ.py", "x = 1\n")
    assert gates._changed(project, base, commit(project)) == ["src/my file ñ.py"]


@pytest.mark.parametrize("role,path,allowed", [
    ("auditor", "sdd/gates.py", False), ("auditor", "tests/test_gates.py", False),
    ("auditor", "AGENTS.yaml", False), ("auditor", "pyproject.toml", False),
    ("auditor", "sdd/verdicts/PHASE_1.yaml", True), ("auditor", AUDIT, True),
    ("implementer", "sdd/gates.py", True), ("implementer", "README.md", True),
    ("implementer", "sdd/verdicts/PHASE_1.yaml", False), ("implementer", "AGENTS.yaml", False),
    ("implementer", SPEC, False), ("ghost", "README.md", False),
])
def test_role_permissions_in_this_repo(role, path, allowed):
    repo = str(Path(__file__).parents[1])
    args = ["check-patterns", "--role", role, "--files", path, "--repo-root", repo]
    assert (CliRunner().invoke(app, args).exit_code == 0) is allowed


def test_hook_without_role_or_config_blocks(project, monkeypatch):
    monkeypatch.delenv("SDD_ROLE", raising=False)
    args = ["check-patterns", "--staged", "--repo-root", str(project)]
    assert CliRunner().invoke(app, args).exit_code == 1
    monkeypatch.setenv("SDD_ROLE", "implementer")
    write(project, "src/new.py", "x = 1\n")
    git(project, "add", "-A")
    assert CliRunner().invoke(app, args).exit_code == 1


def test_pre_push_only_guards_main(project, monkeypatch):
    base = git(project, "rev-parse", "HEAD")
    sha = build(project)
    monkeypatch.chdir(project)
    runner = CliRunner()
    feature = f"refs/heads/x {sha} refs/heads/x {base}\n"
    assert runner.invoke(app, ["gate", "--pre-push"], input=feature).exit_code == 0
    main = f"refs/heads/x {sha} refs/heads/master {base}\n"
    assert runner.invoke(app, ["gate", "--pre-push"], input=main).exit_code == 1
    assert runner.invoke(app, ["gate"]).exit_code == 1


def test_install_hook_writes_pre_push_and_keeps_the_old_one(project):
    hooks = project / ".git" / "hooks"
    (hooks / "pre-push").write_text("#!/bin/sh\necho mine\n")
    assert install_hook("implementer", project)["installed"]
    assert "sdd gate --pre-push" in (hooks / "pre-push").read_text()
    assert "mine" in (hooks / "pre-push.pre-sdd").read_text()


def test_amend_command(project, monkeypatch):
    monkeypatch.chdir(project)
    runner = CliRunner()
    args = ["amend", "--approved-by", "Oscar", "--reason"]
    assert runner.invoke(app, args + [" "]).exit_code == 1
    assert runner.invoke(app, args + ["wrong requirement"]).exit_code == 0


@pytest.mark.parametrize("builder,auditor", [
    ("codex", "claude-opus"),
    ("gemini-3", "codex"),
    ("claude-code", "codex"),
    ("claude-code", "gemini-3"),
])
def test_any_builder_can_be_audited_by_another_family(project, builder, auditor):
    approve(project, build(project, builder=builder), auditor=auditor)
    machine(project).transition("COMPLETED", "auditor")
    assert machine(project).get_state()["current_state"] == "COMPLETED"


# ---------------------------------------------------------------------------
# Phase 8
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("path", ["src/app.py", "docs/notes.md"])
def test_empty_light_paths_disable_light_review(closed, path):
    default = git(closed, "rev-parse", "HEAD")
    write(closed, path, "x = 1\n")
    assert gates.check_push(closed, default, light(closed, commit(closed))) == "approved by light review"
    git(closed, "reset", "-q", "--hard", default)
    write(closed, "AGENTS.yaml", {"light_review": {"paths": []}})
    off = commit(closed)
    write(closed, path, "x = 1\n")
    with pytest.raises(gates.GateError, match="protected"):
        gates.check_push(closed, off, light(closed, commit(closed)))


@pytest.mark.parametrize("kept", [[], [1], [0]])
def test_contract_push_cannot_drop_completed_phases(closed, kept):
    write(closed, STATE, {**saved_state(closed), "completed_phases": [0, 1]})
    base = commit(closed)
    dropped = [p for p in [0, 1] if p not in kept]
    with pytest.raises(gates.GateError, match="cannot lose phases"):
        gates.check_push(closed, base, open_phase_two(closed, completed_phases=kept))
    assert dropped
    git(closed, "reset", "-q", "--hard", base)
    assert "human" in gates.check_push(closed, base, open_phase_two(closed, completed_phases=[0, 1]))


def test_code_push_cannot_drop_completed_phases(project):
    write(project, STATE, {**saved_state(project), "completed_phases": [0]})
    commit(project, "earlier phase")
    head = approve(project, build(project))
    base = contract_commit(project)
    assert gates.check_push(project, base, head)
    write(project, STATE, {**saved_state(project), "completed_phases": []})
    sha = commit(project, "dropped")
    with pytest.raises(gates.GateError, match="cannot lose phases"):
        gates.check_push(project, base, approve(project, sha))


def test_one_version_2_0_0():
    repo = Path(__file__).resolve().parents[1]
    declared = tomllib.loads((repo / "pyproject.toml").read_text(encoding="utf-8"))
    assert declared["project"]["version"] == sdd.__version__ == "2.0.0"
