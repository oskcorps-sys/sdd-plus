"""Hard gates, exercised against real git repositories."""

import subprocess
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


def build(root, builder="sonnet"):
    """REFINED -> AUDITING, then commit the code. Returns that commit."""
    m = machine(root)
    m.transition("LOCKED", "auditor", approved_by="Oscar")
    m.transition("IMPLEMENTING", "implementer")
    write(root, "src/app.py", "def add(a, b):\n    return b + a\n")
    m.transition("AUDITING", "implementer", executor=builder)
    return commit(root, "build")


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
    assert machine(project).get_state()["current_state"] == "COMPLETED"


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


def test_three_rejected_rounds_escalate(project):
    build(project)
    m = machine(project)
    for _ in range(gates.MAX_ROUNDS):
        m.transition("IMPLEMENTING", "auditor")
        m.transition("AUDITING", "implementer", executor="sonnet")
    with pytest.raises(gates.GateError, match="escalate"):
        m.transition("IMPLEMENTING", "auditor")
    m.transition("IMPLEMENTING", "auditor", approved_by="Oscar")


def test_push_needs_verdict(project):
    base = git(project, "rev-parse", "HEAD")
    sha = build(project)
    with pytest.raises(gates.GateError):
        gates.check_push(project, base, sha)
    head = approve(project, sha)
    assert gates.check_push(project, base, head) == "approved by external auditor"


def test_light_review(project):
    base = git(project, "rev-parse", "HEAD")
    write(project, "src/app.py", "def add(a, b):\n    return b + a\n")
    sha = commit(project)
    write(project, "sdd/verdicts/LIGHT.yaml",
          verdict(sha, auditor="opus", tier="light", requirements=[]))
    head = commit(project)
    assert gates.check_push(project, base, head) == "approved by light review"

    write(project, CONTRACT, {"acceptance_tests": []})
    with pytest.raises(gates.GateError, match="protected"):
        gates.check_push(project, base, commit(project))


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
