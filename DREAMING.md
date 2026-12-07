# Dreaming

The consolidation pass. Mechanical findings come from `flow dream`; this file is
the judgement layer on top of them.

## Contract

- Read everything in the state checkout and every checkout named in
  `flow.toml`.
- Write designs, features and decisions **in place**, in one commit, with
  `flow check` green and `flow verify --stamp` run for every design it touched.
- Delete what retires: a landed feature, a superseded decision. Git history is
  the audit; the commit subject carries the counts.
- Never edit a claim so its check passes. Fix the code, or record in a decision
  that the claim was wrong.
- Never edit a decision to match a new choice. Write the new decision, cite it
  from the design, delete the old file in the same commit.

A pass that cannot be reviewed as one `git diff` is not finished.

## When

- After a batch of merges (cheap trigger: a pre-push hook that warns only).
- On a schedule, for designs nobody has touched.
- Before a planning session, so it starts from the current truth.

The trigger is deliberately not wired yet: first make the pass cheap enough to
run often, then choose what schedules it.

## The pass

1. **Re-read the principles.** A finding that contradicts one outranks a finding
   that contradicts a claim.
2. **Run `flow dream`.** Do not hand-collect what is already mechanical.
3. **Triage each error**, with evidence in hand:
   - `claim-false` — read the file, `git log -p` the change, and decide whether
     the code is wrong or the projection is. A design that catches up to a bug
     is a lost decision.
   - `scope-drift` — the diff is the evidence. Name which claims it invalidates
     and which it leaves true, then re-verify and stamp.
   - `verified-commit-unknown` — history moved (rebase, force-push, re-clone).
     Re-verify against the current commit and say so in the commit message.
   - `decision-dangling` — the claim a decision justifies was renamed or
     deleted. Re-point the decision or delete it; a decision that justifies
     nothing is ceremony.
   - `feature-done-unlanded` — the feature claimed a landing that never
     happened. Land the claim, or reopen the feature.
4. **Prune.** `feature-prunable` is mechanical: delete those features. A
   decision is prunable by judgement — superseded, or its reason is now obvious
   in the design text. Delete it and name its path and id in the subject.
5. **Consolidate what has no finding**: merge duplicate claims across designs,
   split a design drifting on two unrelated axes, demote a claim to `judgement`
   with evidence when it cannot be mechanical, delete a retired design.
6. **Commit once.** Subject: `dream: <n> findings, <p> prunable, <k>/<m> claims
   hold`, plus the paths of anything deleted. `git log --grep=^dream:` is then
   the drift trend.

## Anti-patterns

- Editing a claim's text so the check passes.
- Deleting a claim to clear drift.
- Deleting a feature whose landed claim does not currently hold.
- Leaving a superseded decision in the tree "for history".
- Applying a design edit in the same commit as the code it describes when the
  edit is a real change of intent; that deserves its own review.
