# ai-sdlc

A stateless SDLC control plane over GitHub Issues, a file-registry graph
checker, and the generic agent phase skills. The CLI keeps no local state.

A **feature** is an issue labeled `type:feature`; its **tasks** are sub-issues
linked with blocked-by edges; **approval** is the `status:approved` label plus a
comment holding the canonical design hash. Point the CLI at any GitHub
repository with `$SDLC_REPO` or `--repo`; this project stores nothing itself.

## Install

`sdlc_issues.py` is stdlib-only Python 3.11+.

```sh
uv tool install .      # or: pipx install .
ai-sdlc --help
```

Run from a checkout without installing:

```sh
python3 sdlc_issues.py --help
```

## Usage

```text
ai-sdlc list [--all] [--repo OWNER/REPO] [--format human|path|json]
ai-sdlc show FEATURE                   # body + comment thread
ai-sdlc status FEATURE                 # design hash, approval, task counts
ai-sdlc next [FEATURE]                 # next ready task, or the blocker
ai-sdlc rank [--json] [--theme T]      # ready features in ranking order
ai-sdlc approve FEATURE [--yes]        # human gate: label + hash comment
ai-sdlc new SLUG --repo OWNER/REPO --criterion TEXT [--criterion TEXT ...]
ai-sdlc task add FEATURE TITLE [--needs T1,T2|10,12]
ai-sdlc task edit ISSUE [--needs T1,T2|10,12] [--title TITLE]
ai-sdlc task start|done|cancel ISSUE
ai-sdlc complete|cancel FEATURE
ai-sdlc tui                            # persistent fzf dashboard over open features
ai-sdlc review FEATURE [--dry-run]     # revdiff review -> issue comment
ai-sdlc comment FEATURE                # comment in $EDITOR
ai-sdlc check [--features] [--repo OWNER/REPO]  # file registry or feature criteria
ai-sdlc graph [--dir DIR] [--format mermaid|ascii|terminal]
ai-sdlc drift --repos-root DIR [--dir DIR]
```

`SDLC_REPO` must name the repository that holds the issues, or pass `--repo`.
`ai-sdlc new` refuses to create a feature without at least one `--criterion`.
The body carries a `## Acceptance criteria` checklist; each item is one
observable statement, and empty, placeholder (`TBD`, `Pending`), or vague
(`better`, `robust`, `improve`, `reasonable`, `as needed`) items are rejected.
`ai-sdlc check --features` applies the same rule to every open feature and also
fails a done feature whose criteria are still unchecked.

## Interactive dashboard (`ai-sdlc tui`)

`ai-sdlc tui` opens one fzf session over a single GraphQL snapshot. Features sit
at the bottom with the detail preview above: approval state and hashes, every
task's state, and ready/blocked counts. `enter` opens a feature's tasks, `esc`
returns, and `ctrl-r` re-reads the registry. The session keeps no state after
it exits, and agents keep using the non-interactive commands.

| Key | Action |
| --- | --- |
| `enter` / `esc` | open a feature's tasks / back (or quit) |
| `ctrl-r` | re-snapshot and reload |
| `alt-s` | `show` (paged body; task detail in the task view) |
| `alt-n` | `next` (next ready task) |
| `alt-a` | `approve` (live-hash prompt, TTY only) |
| `alt-c` | `complete` (confirms; refuses open tasks) |
| `alt-x` | `cancel` (confirms) |
| `alt-v` | `review` (revdiff -> comment) |
| `alt-t` | `task start` |
| `alt-e` | `task done` (confirms; closes it) |
| `alt-g` | `task cancel` (confirms) |
| `alt-o` | open the issue in a browser |

The dashboard needs a recent fzf (0.75 verified) for `--id-nth`, `--track`,
`transform`, and `transform-header`.

## File registry

`ai-sdlc graph`, `ai-sdlc check --dir DIR`, and `ai-sdlc drift` read a
directory of Markdown records with TOML frontmatter (`+++` fences): features,
tasks, invariants, decisions, and evidence pins. `load` is hermetic unless
`--repos-root` points at a tree of sibling checkouts; `drift` is the strict
gate where an unresolvable cross-repo pin is an error.

The default registry directory is `registry/`; pass `--dir` to point anywhere.

## File-state `flow`

`flow.py` is the file-state companion to the issue registry. A private state
checkout holds principles, designs, decisions and features in one git tree;
`flow` reads that checkout and the code checkouts it names.

```text
flow status             # designs, claim counts, verified commits, features
flow check              # structural: ids, refs, pins, check shapes
flow verify [--stamp]   # run claims against the world; stamp passing designs
flow dream [--message]  # reconcile; the pass edits in place, git is the audit
```

The model is four rules: a design is checkable claims over a declared
`repo:glob` scope; a decision is history, deleted rather than superseded when it
retires; a done feature must land claims in the design it targets; and a
principle is content-addressed, so editing one drifts every projection that
pinned it. `dream` adds the cross-time checks (scope drift since a verified
commit, unlanded decisions, unlanded features, uncovered in-scope files) and
names what the pass should prune. The judgement half of the pass — what to
delete, what to consolidate — is in `DREAMING.md`.

### The commit gate

Personal work lands by direct commit, so the structural gate runs on the client:

```sh
/path/to/ai-sdlc/hooks/install.sh /path/to/ai-sdlc-state   # sets core.hooksPath
```

The hook lives in this repo, so one copy gates every state checkout and a change
to the gate is a diff here. It refuses a commit whose graph does not parse or
whose references dangle, refuses any change under `principles/` that is not in
`principles/proposed/`, and stamps designs whose claims hold in the same commit.
A claim that fails on a design that has never been verified is `claim-pending`
(warn) until `[dream] grace_hours` elapses, so state may lead code.

## Skills

`skills/` holds the agent phase skills: `sdlc`, `research`,
`design-brainstorm`, `grill-me`, `review`, `test-driven-development`,
`resolve-pr`, and `agents-run`. `sdlc` orchestrates the full funnel against the
private issue ledger named by `$SDLC_REPO`.

## Tests

```sh
cd tests && python3 -m unittest discover -s .
```
