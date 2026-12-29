# Gates: fewer permissions, harder locks

## Flow: two human approvals per phase

1. **Contract pull request.** SPEC, CONTRACT and the LOCKED state, nothing else. The human
   approves it on GitHub. From then on the protected branch holds the approved contract.
2. **Runs without asking:** implement -> `sdd audit` -> external verdict -> fix -> repeat.
   The third rejection, or any ambiguity, stops the agent and calls the human.
3. **Code pull request.** The human approves it.

With auto-merge on (see setup) each approval is one click: GitHub merges by itself afterwards.

Commands: `sdd transition LOCKED --role auditor --approved-by NAME`, then
`sdd transition AUDITING --role implementer --executor MODEL` to record who built.

## Contract is inviolable

The reference is the contract **on the protected branch**, not the state file in the working
copy. Changing the contract and its fingerprint together, or editing the state to unlock it,
blocks the push. If the contract was wrong: `sdd amend --approved-by NAME --reason WHY` and a
new contract pull request. The audit starts over. The amendment history is append-only, a phase
cannot be abandoned while it is open, and a COMPLETED phase accepts no more code: open a new one.

`acceptance_tests` needs names, no duplicates and at least one test that runs. `sdd audit`
requires each to have run and passed, not just to exist. `kind: criterion` entries cannot run:
the external verdict must review each one.

## External verdict

The auditor is a different model **family** from the implementer. It never edits code: a commit
with a verdict may hold only bookkeeping. The file is `sdd/verdicts/PHASE_N.yaml` (prompt:
`sdd/prompts/EXTERNAL_AUDIT.md`). Severities: `blocker`, `major` (APPROVED only with a
`justification`), `minor`. No evidence, no finding: the file is rejected as malformed.

Going back to the builder needs a REJECTED audit or verdict on the current code. Only external
rejections count towards the limit of three, and only from another family.

New vendor: add it under `model_families` in `AGENTS.yaml`. No code change.

## Light review

For low-risk work when the last phase is COMPLETED (not after DRAFT or `sdd amend`): a fresh chat with a stronger model, same family allowed,
reviews the commits and writes `sdd/verdicts/LIGHT.yaml` with `tier: light` and what it checked
under `requirements`. It covers only `src/`, `tests/`, `docs/`, `README.md` and `CHANGELOG.md`,
or `light_review.paths` in the protected branch. Never `sdd/`, `.github/`, `AGENTS.yaml`,
`pyproject.toml`, `conftest.py`, `tests/**/__init__.py` or this file. An entry ending in `/` is a
folder; any other is one exact file. `light_review.paths: []` turns light review off.

## Server lock (one-time setup by the human)

`.github/workflows/sdd-gate.yml` runs from the protected branch, so a pull request cannot change
the rules that judge it. It does nothing until it is on the default branch and these are set:

1. **Settings > Environments > New**: `sdd-human-approval`. Required reviewers: you. Leave
   "Prevent self-review" off if you are the only account.
2. **Settings > Rules > Rulesets > New branch ruleset** on the default branch, with an empty
   bypass list:
   - Require a pull request. Block force pushes and deletions.
   - Require the status checks `sdd-tests`, `sdd-gate` and `sdd-human-approval` (all three: a
     skipped job counts as passed), each with **GitHub Actions** as its source.
   - **Require branches to be up to date before merging.** Without it, a pull request checked
     against an old contract could merge after the contract changed.
3. **Agent credentials**: a fine-grained token for this repository with only *Contents* and
   *Pull requests* read/write. No *Workflows*, *Administration*, *Actions*, *Environments* or
   *Deployments*. **An agent that uses your own login can approve as you.** *Workflows* matters:
   whoever can push a workflow can create checks with these same names.
4. **Settings > General > Allow auto-merge** (optional): saves you the second click.

The workflow installs this package from the repository itself. In another project, replace
`pip install .` in the `sdd-gate` job with a pinned release of SDD+.

The first merge of this workflow is judged by the human alone: the lock is not there yet.

## Limits

- `--approved-by`, `--executor` and `auditor_model` are declared text. Real approval is the
  environment review on GitHub; the human confirms there that the verdict is the auditor's.
- `git push --no-verify` skips the local hook. The server lock does not depend on it.
- Local files, including the state and `.sdd-role`, can be edited by an agent. That can fool
  local commands, not the comparison with the protected branch.
- CI runs the tests of the pull request, and that code can lie or forge its own report. Finding
  that is the auditor's job. The job has no secrets, no write token and must never use a cache.
- A project whose `AGENTS.yaml` omits `enforcement.mode` is `strict_allowlist`: a role may only
  touch its `allowed_file_patterns`. `mode: denylist` keeps the older, more permissive behavior,
  which only blocks what is listed.
