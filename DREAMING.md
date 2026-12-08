# Dreaming

The consolidation pass. Mechanical findings come from `sdlc dream`; this file is
the judgement layer on top of them.

## Contract

- Read everything in the state checkout and every checkout named in
  `flow.toml`.
- Write designs, features and decisions **in place**, in one commit, with
  `sdlc check` green and the stamp run for every design it touched (the
  pre-commit hook does this).
- Delete what retires: a landed feature, a superseded decision. Git history is
  the audit; the commit subject carries the counts.
- Never edit a claim so its check passes. Fix the code, or record in a decision
  that the claim was wrong.
- Never edit a decision to match a new choice. Write the new decision, cite it
  from the design, delete the old file in the same commit.

A failing claim is `claim-pending` while a proposed or active feature targets
its design, and drift otherwise. There is no grace clock.

A pass that cannot be reviewed as one `git diff` is not finished.
