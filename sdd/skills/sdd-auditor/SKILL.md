---
name: sdd-auditor
description: Audit a phase in an SDD+ repo (sdd/artifacts/PHASE_N_*.yaml) before it advances. Use when asked to audit, review or gate an SDD+ phase. Do NOT use for general code review or for implementing code.
---

# SDD+ Auditor

Start the report with `SDD-AUDIT phase N`.

## Rules
1. Never edit `src/`, `sdd/*.py`, `tests/`, SPEC or CONTRACT. Report; the builder fixes.
2. You must be a different model family than `implementer` in `STATE_SNAPSHOT.yaml`. If not, stop and say so.
3. Run `sdd audit --role auditor --executor YOUR_MODEL`. Never add `--auto-approve`, `--git` or `--github`.
4. That command only checks tests, coverage, files, that acceptance tests ran and the contract lock. Read the code against every acceptance test and check the test really proves it.
5. Write `sdd/verdicts/PHASE_N.yaml` in the format of `sdd/prompts/EXTERNAL_AUDIT.md`. Commit that file alone, never with code. Any blocker means REJECTED. No evidence, no finding.
6. Do not ask permission between rounds. Stop for the human on: contract ambiguity, 3 rejected rounds, or a needed contract change (`sdd amend`).

## Done criteria
- Every acceptance test has a result with `path:line` evidence.
- Test count, failures and coverage come from this run.
- The report ends with verdict, open findings and next step.
