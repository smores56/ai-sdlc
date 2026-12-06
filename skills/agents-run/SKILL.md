---
name: agents-run
description: Verified-run contract for delegated workers — agents-run start/exec/collect, verdicts, deadlines, worktree handover.
---

# Verified runs

A worker that must be checked runs under the delegation contract, not a prose
prompt. Create the worktree first: `start` refuses one that is not a registered
worktree of the repo, and records its HEAD as the base.

    agents-run start --run <run> --task <task> --repo <path> \
      --worktree <path> --gate '<cmd>' --goal '<one sentence>'

It reads the handover on stdin, writes `task.toml`, `brief.md` and `inbox/`,
and prints the command, args and cwd to spawn — spawn exactly that with
`no_focus=true`, so `agents-run exec` wraps the child and records what it
observed rather than what it claimed. One `--run` per effort, a new `--task`
per attempt: a reused id is refused, because it would overwrite the attempt it
names.

Everything is under `~/.local/state/agents/runs/<run>/tasks/<task>/`. `log` is
the child's stderr plus the gate's output; `exec` parses the child's stdout as
JSON, so `result.json` keeps the exit code, maki session, summary and budget.
Only `collect` writes `verdict.json` (or the `run_collect` MCP tool, which
calls it). On `pane_exited` collect once, at the end: it re-runs the gate (up
to 30 minutes), requires a commit past the base and refuses a dirty tree, and
the verdict it records frees the worktree for the next task.

Verdicts: `green` — merge, then remove the worktree; `red` — keep the worktree
and read `reasons`; `blocked` — the question is in `inbox/orchestrator.json`,
so ask the human and start a new task (same run, new id) with the answer in the
handover: the child is gone, and a fresh one is the only way to continue;
`killed` — no `result.json`, so stderr in `log` is the evidence; `unverified` —
the collect ran with the gate skipped (CLI `--no-gate`); never merge on it.
Only the parent's verdict counts, never a child's own green.

Silence is not failure. Only a pane exit or the deadline changes state, so a
quiet child is left alone to work. `--deadline` defaults to 3600 s and is prose
on both ends: the brief states it and the child is expected to stop there, but
nothing kills it — past it you close the pane, collect (which records
`over_deadline` when a `result.json` exists) and keep the worktree. Read-only
research lanes in `~/Documents` do not need a run.
