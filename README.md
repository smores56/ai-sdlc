# ai-sdlc

One `sdlc` CLI over a state tree that is the whole ledger. No GitHub Issues, no
local database: a feature is a directory, a task is a directory, a review is a
file, and git is the history.

Two modules, both stdlib-only Python 3.11+:

- `sdlc_check.py` — the checker the pre-commit hook imports: `check`, `verify`,
  `dream`, `status`.
- `sdlc_commands.py` — the command surface: `list`, `show`, `next`, `approve`,
  `review`, `promote`, `complete`, `cancel`.

## Install

```sh
uv tool install .      # or: pipx install .
sdlc --help
```

Run from a checkout without installing:

```sh
python3 sdlc_commands.py --help
```

## Layout

    principles/<slug>/principle.md
    designs/<slug>/design.md
    designs/<slug>/decisions/<slug>/decision.md
    features/<slug>/feature.md
    features/<slug>/tasks/<slug>/task.md
    features/<slug>/reviews/<timestamp>.md
    ideas/<slug>/idea.md

The node id is derived from the path (`design:<slug>`), never from a field.
Frontmatter carries structure — title, targets, blocked_by, claims, verify,
principle pins. `state.json` beside a node carries what the tools write:
status, approval, lands, priority, verified.

## The gate

`hooks/install.sh <state checkout>` points `core.hooksPath` at this repository's
`hooks/`, so one copy gates every state checkout. The hook refuses a graph that
does not parse or a reference that dangles, and stamps every design whose claims
hold, staging exactly the `designs/*/state.json` files it wrote. A design whose
scope repo has uncommitted changes is not stamped: a stamp freezes a commit.

## Approval

`sdlc approve <feature>` records `{at, sha}` in the feature's `state.json`,
where the sha covers `feature.md` and every `tasks/*/task.md`. `sdlc next`
refuses on a mismatch. It is run on the human's word; there is no prompt.
