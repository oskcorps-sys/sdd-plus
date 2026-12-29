"""sdd gate / sdd amend."""

import sys
from pathlib import Path

import typer

from sdd import gates
from sdd.state_machine.machine import StateMachine


def gate(
    base: str = typer.Option("", "--base", help="Commit already on the protected branch."),
    head: str = typer.Option("HEAD", "--head", help="Commit that wants to enter."),
    junit: str = typer.Option("", "--junit", help="JUnit report: acceptance tests must have passed."),
    pre_push: bool = typer.Option(False, "--pre-push", help="Read git pre-push lines from stdin."),
) -> None:
    """Block unaudited changes from entering main/master."""
    root = Path.cwd()
    if pre_push:
        ranges = []
        for line in sys.stdin.read().splitlines():
            _, local_sha, remote_ref, remote_sha = line.split()
            if remote_ref not in gates.PROTECTED_BRANCHES:
                continue
            if set(local_sha) == {"0"}:
                typer.echo(f"BLOCKED: deleting {remote_ref}", err=True)
                raise typer.Exit(1)
            ranges.append((gates.EMPTY_TREE if set(remote_sha) == {"0"} else remote_sha, local_sha))
    else:
        if not base:
            typer.echo("BLOCKED: --base is required", err=True)
            raise typer.Exit(1)
        ranges = [(base, head)]
    passed = gates.passed_tests(Path(junit)) if junit else None
    for start, end in ranges:
        try:
            typer.echo(f"OK: {gates.check_push(root, start, end, passed)}")
        except gates.GateError as exc:
            typer.echo(f"BLOCKED: {exc}", err=True)
            raise typer.Exit(1)


def amend(
    approved_by: str = typer.Option(..., "--approved-by", help="Human who approves the change."),
    reason: str = typer.Option(..., "--reason", help="Why the contract must change."),
) -> None:
    """Unlock the contract with a recorded human approval. Back to DRAFT."""
    try:
        StateMachine().amend(approved_by, reason)
    except (ValueError, FileNotFoundError) as exc:
        typer.echo(f"FAIL: {exc}", err=True)
        raise typer.Exit(1)
    typer.echo("OK: contract unlocked, state DRAFT. The audit starts over.")
