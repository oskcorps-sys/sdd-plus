"""Hard gates, exercised against real git repositories."""

import subprocess
import sys
from pathlib import Path

import pytest
import yaml
from typer.testing import CliRunner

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


def test_light_review(project):
    base = git(project, "rev-parse", "HEAD")
    write(project, "src/app.py", "def add(a, b):\n    return b + a\n")
    sha = commit(project)
    with pytest.raises(gates.GateError, match="requirements"):
        gates.check_push(project, base, light(project, sha, requirements=[]))
    assert gates.check_push(project, base, light(project, sha)) == "approved by light review"


@pytest.mark.parametrize("path", [
    "pyproject.toml", "sdd/state-machine/STATE_MACHINE.yaml", "sdd/gates.py", "AGENTS.yaml",
    ".github/workflows/ci.yml", "tests/conftest.py", "docs/GATES.md", "setup.py",
    "sdd/verdicts/run.py", "sdd/handoffs/run.sh",
])
def test_light_review_never_covers_the_gates(project, path):
    base = git(project, "rev-parse", "HEAD")
    write(project, path, "x: 1\n")
    with pytest.raises(gates.GateError, match="protected"):
        gates.check_push(project, base, light(project, commit(project)))


def test_light_paths_come_from_the_protected_branch(project):
    config = {"light_review": {"paths": ["docs/", "sdd/"]}, "roles": {}}
    write(project, "AGENTS.yaml", config)
    base = commit(project)
    write(project, "src/app.py", "x = 1\n")
    with pytest.raises(gates.GateError, match="protected"):
        gates.check_push(project, base, light(project, commit(project)))
    write(project, "src/app.py", "def add(a, b):\n    return a + b\n")
    write(project, "sdd/gates.py", "x = 1\n")
    with pytest.raises(gates.GateError, match="sdd/gates.py"):
        gates.check_push(project, base, light(project, commit(project)))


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
        "@pytest.mark.parametrize('n', [1, 2])\ndef test_mixed(n): assert n == 1\n")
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
