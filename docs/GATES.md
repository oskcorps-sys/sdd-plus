# Gates: fewer permissions, harder locks

## Flow

1. **Human approves the contract** (`sdd transition LOCKED --role auditor --approved-by NAME`).
   SPEC and CONTRACT are fingerprinted.
2. **Runs without asking:** implement -> `sdd audit` -> external verdict -> fix -> repeat.
   After 3 rejected rounds, or any ambiguity, the agent stops and calls the human.
3. **Human approves the merge.**

`sdd transition AUDITING --role implementer --executor MODEL` records who built.

## Contract is inviolable

A change to a locked SPEC or CONTRACT blocks transitions, audits and pushes.
If the contract was wrong: `sdd amend --approved-by NAME --reason WHY`. The state
returns to DRAFT and the audit starts over.

## External verdict

The auditor is a different model **family** from the implementer. It never edits
code. Its verdict is committed as `sdd/verdicts/PHASE_N.yaml`
(prompt: `sdd/prompts/EXTERNAL_AUDIT.md`). Severities: `blocker`, `major`
(APPROVED only with a `justification`), `minor`. No evidence, no finding: the
file is rejected as malformed.

## Light review

For low-risk work outside an open phase (state not LOCKED, IMPLEMENTING or
AUDITING): a fresh chat with a stronger model reviews the unpushed commits and
writes `sdd/verdicts/LIGHT.yaml` with `tier: light`. It can never cover
contracts, state, gates, schemas, the CLI, CI or `AGENTS.yaml`.

## Enforcement and its limits

`sdd install-hooks` adds a pre-push hook (`sdd gate`) that guards pushes to
`main`/`master`. Feature branches push freely, so an external auditor can read
them. Server side: `sdd gate --base SHA --head SHA`.

These gates stop mistakes and shortcuts, not a hostile agent:

- Model names are self-declared.
- `git push --no-verify` skips the hook, and merging on GitHub never runs it.
- An agent with write access can edit the state file or the gate code itself.

For a real lock, protect the branch and run `sdd gate` as a required CI check
from a trusted copy of this package. That is not configured yet.

The implementer role may not commit verdict files; the human or the auditor does.
