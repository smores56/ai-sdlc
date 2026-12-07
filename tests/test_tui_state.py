"""The dashboard reads a state checkout read-only and refreshes it in place."""

import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest

from support import CLI, run_cli, write_script

import sdlc_issues

FAKE_FZF = '''#!{python}
import json, os, sys

with open(os.environ["FAKE_FZF_LOG"], "a") as fh:
    fh.write("ARGS " + json.dumps(sys.argv[1:]) + "\\n")
    for row in sys.stdin.read().splitlines():
        fh.write("ROW " + row + "\\n")
sys.exit(0)
'''

FAKE_GH = '''#!{python}
import os

with open(os.environ["FAKE_GH_LOG"], "a") as fh:
    fh.write("called\\n")
sys.exit(1)
'''

FAKE_EDITOR = '''#!{python}
import os, sys

with open(os.environ["EDITOR_LOG"], "a") as fh:
    for path in sys.argv[1:]:
        fh.write(path + "\\n")
sys.exit(0)
'''

FEATURE = '''+++
id = "feature:{slug}"
title = "{title}"
status = "{status}"
targets = {targets}
principles = {principles}
+++
## Intent

{intent}

## Delta

{delta}
'''

TASK = '''+++
id = "task:{slug}"
title = "{title}"
status = "{status}"
feature = "feature:{feature}"
{blocked}+++
{body}
'''


def write_text(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as fh:
        fh.write(text)


def toml_table(values):
    if not values:
        return "{}"
    return "{ %s }" % ", ".join(
        "%s = %s" % (json.dumps(key), json.dumps(values[key]))
        for key in sorted(values))


def feature(tree, slug, title, status, targets=(), principles=None,
            intent="", delta=""):
    write_text(
        os.path.join(tree, "features", slug, "feature.md"),
        FEATURE.format(
            slug=slug, title=title, status=status,
            targets=json.dumps(list(targets)),
            principles=toml_table(principles or {}),
            intent=intent, delta=delta,
        ),
    )


def task(tree, slug, title, status, feature_slug, body, blocked_by=()):
    blocked = ""
    if blocked_by:
        blocked = "blocked_by = %s\n" % json.dumps(list(blocked_by))
    write_text(
        os.path.join(tree, "features", feature_slug, "tasks", slug + ".md"),
        TASK.format(
            slug=slug, title=title, status=status,
            feature=feature_slug, blocked=blocked, body=body,
        ),
    )


class StateDashboardTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = self.tmp.name
        self.tree = os.path.join(self.root, "state-tree")
        self.bin = os.path.join(self.root, "bin")
        self.tui = os.path.join(self.root, "tui")
        self.logs = os.path.join(self.root, "logs")
        for path in (self.tree, self.bin, self.tui, self.logs):
            os.makedirs(path)
        os.chmod(self.tui, 0o700)
        self.fzf_log = os.path.join(self.logs, "fzf.jsonl")
        self.gh_log = os.path.join(self.logs, "gh.jsonl")
        self.editor_log = os.path.join(self.logs, "editor.jsonl")
        self.editor = write_script(self.bin, "editor", FAKE_EDITOR)
        write_script(self.bin, "fzf", FAKE_FZF)
        write_script(self.bin, "gh", FAKE_GH)
        write_text(os.path.join(self.tree, "flow.toml"),
                   '[repos]\ntool = "../ai-sdlc"\n')
        self.build_tree()

    def build_tree(self):
        feature(
            self.tree, "alpha", "Alpha feature", "active",
            targets=("design:one", "design:two"),
            principles={"principle:files-are-the-record": "abc123"},
            intent="Alpha intent line.", delta="Alpha delta line.",
        )
        task(self.tree, "alpha-one", "First task", "done", "alpha",
             "Verify: first task.")
        task(self.tree, "alpha-two", "Second task", "proposed", "alpha",
             "Verify: second task.", blocked_by=("task:alpha-three",))
        task(self.tree, "alpha-three", "Third task", "proposed", "alpha",
             "Verify: third task.")
        feature(
            self.tree, "beta", "Beta feature", "proposed",
            intent="Beta intent.", delta="Beta delta.",
        )
        task(self.tree, "beta-one", "Beta first", "done", "beta",
             "Verify: beta first.")
        task(self.tree, "beta-two", "Beta second", "active", "beta",
             "Verify: beta second.")

    def env(self, cwd=None, tui_state=True):
        env = dict(os.environ)
        env["PATH"] = self.bin + os.pathsep + env.get("PATH", "")
        env["SDLC_REPO"] = "test/repo"
        env["FAKE_FZF_LOG"] = self.fzf_log
        env["FAKE_GH_LOG"] = self.gh_log
        env["EDITOR_LOG"] = self.editor_log
        env["GIT_EDITOR"] = self.editor
        env["VISUAL"] = self.editor
        env["EDITOR"] = self.editor
        # The machine's own checkout must not decide what a test reads.
        env.pop("AI_SDLC_STATE", None)
        if tui_state:
            env["SDLC_TUI_STATE"] = self.tui
        else:
            env.pop("SDLC_TUI_STATE", None)
        return env

    def run_cli(self, *args, **kwargs):
        return run_cli(args, self.env(kwargs.get("cwd"),
                                      kwargs.get("tui_state", True)))

    def run_in(self, cwd, *args):
        return subprocess.run(
            [sys.executable, CLI, *args],
            cwd=cwd, capture_output=True, text=True,
            env=self.env(cwd, tui_state=False),
            stdin=subprocess.DEVNULL,
        )

    def state_text(self, name):
        with open(os.path.join(self.tui, name)) as fh:
            return fh.read()

    def fzf_calls(self):
        calls, rows = [], []
        if not os.path.exists(self.fzf_log):
            return calls, rows
        with open(self.fzf_log) as fh:
            for line in fh:
                if line.startswith("ARGS "):
                    calls.append(json.loads(line[len("ARGS "):]))
                elif line.startswith("ROW "):
                    rows.append(line[len("ROW "):].rstrip("\n"))
        return calls, rows

    def tree_contents(self):
        contents = {}
        for directory, _, names in os.walk(self.tree):
            for name in names:
                path = os.path.join(directory, name)
                with open(path, "rb") as fh:
                    contents[os.path.relpath(path, self.tree)] = fh.read()
        return contents

    def start(self):
        result = self.run_cli("tui", "--state", self.tree)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_state_dashboard_lists_features_read_only(self):
        before = self.tree_contents()
        self.start()
        listing = self.state_text("list")
        self.assertIn(
            "feature:alpha\t[active] feature:alpha  Alpha feature · 1/3 done · 2 targets",
            listing)
        self.assertIn(
            "feature:beta\t[proposed] feature:beta  Beta feature · 1/2 done · 0 targets",
            listing)

        header = self.run_cli("_tui", "header").stdout
        self.assertIn(self.tree, header)
        self.assertIn("read-only", header)
        self.assertIn("enter:open", header)
        self.assertIn("esc:quit", header)
        self.assertIn("ctrl-r:refresh", header)

        calls, _ = self.fzf_calls()
        self.assertEqual(len(calls), 1)
        bound = [calls[0][index + 1]
                 for index, value in enumerate(calls[0]) if value == "--bind"]
        self.assertEqual(sorted(item.split(":", 1)[0] for item in bound),
                         ["ctrl-r", "enter", "esc"])
        self.assertTrue(any(arg.startswith("--listen=") for arg in calls[0]))
        self.assertFalse(os.path.exists(self.gh_log))
        self.assertEqual(self.tree_contents(), before)

    def test_enter_lists_tasks_and_previews_them(self):
        self.start()
        self.assertEqual(
            self.run_cli("_tui", "key", "enter", "feature:alpha").returncode, 0)
        self.assertEqual(self.state_text("mode").strip(), "tasks:feature:alpha")
        listing = self.state_text("list")
        self.assertIn("task:alpha-one\t[done] task:alpha-one  First task", listing)
        self.assertIn(
            "task:alpha-two\t[blocked] task:alpha-two  Second task  <- task:alpha-three",
            listing)
        self.assertIn(
            "task:alpha-three\t[proposed] task:alpha-three  Third task", listing)

        feature = self.run_cli("_tui", "preview", "feature:alpha").stdout
        self.assertIn("feature:alpha", feature)
        self.assertIn("status=active", feature)
        self.assertIn("targets=design:one, design:two", feature)
        self.assertIn("principles:", feature)
        self.assertIn("principle:files-are-the-record = abc123", feature)
        self.assertIn("Alpha intent line.", feature)
        self.assertIn("Alpha delta line.", feature)

        task = self.run_cli("_tui", "preview", "task:alpha-two").stdout
        self.assertIn("task:alpha-two", task)
        self.assertIn("status=blocked", task)
        self.assertIn("blocked_by=task:alpha-three", task)
        self.assertIn("Verify: second task.", task)

        header = self.run_cli("_tui", "header").stdout
        self.assertIn(self.tree, header)
        self.assertIn("read-only", header)
        self.assertIn("esc:back", header)

    def test_enter_on_a_task_opens_its_file(self):
        self.start()
        self.assertEqual(
            self.run_cli("_tui", "key", "enter", "feature:alpha").returncode, 0)
        self.assertEqual(
            self.run_cli("_tui", "key", "enter", "task:alpha-one").returncode, 0)
        with open(self.editor_log) as fh:
            opened = fh.read().splitlines()
        self.assertEqual(
            opened,
            [os.path.join(self.tree, "features", "alpha", "tasks",
                          "alpha-one.md")])

    def test_state_mode_refuses_mutating_actions(self):
        self.start()
        result = self.run_cli("_tui", "key", "approve", "feature:alpha")
        self.assertEqual(result.returncode, 1)
        self.assertIn("read-only", result.stderr)

    def test_refresh_rescans_the_tree_without_touching_it(self):
        self.start()
        before = self.tree_contents()
        feature(self.tree, "gamma", "Gamma feature", "proposed")
        self.assertEqual(self.run_cli("_tui", "key", "refresh").returncode, 0)
        self.assertIn("feature:gamma", self.state_text("list"))
        after = self.tree_contents()
        self.assertIn("features/gamma/feature.md", after)
        del after["features/gamma/feature.md"]
        self.assertEqual(after, before)
        self.assertFalse(os.path.exists(self.gh_log))

    def test_working_directory_resolves_the_state_tree(self):
        result = self.run_in(self.tree, "tui")
        self.assertEqual(result.returncode, 0, result.stderr)
        _, rows = self.fzf_calls()
        self.assertTrue(any("feature:alpha" in row for row in rows))
        self.assertTrue(any("feature:beta" in row for row in rows))
        self.assertFalse(os.path.exists(self.gh_log))

    def test_env_names_the_state_tree_from_any_directory(self):
        empty = os.path.join(self.root, "empty")
        os.makedirs(empty)
        os.chmod(empty, 0o700)
        env = self.env(empty, tui_state=False)
        env["AI_SDLC_STATE"] = self.tree
        result = subprocess.run(
            [sys.executable, CLI, "tui"], cwd=empty, capture_output=True,
            text=True, env=env, stdin=subprocess.DEVNULL,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        _, rows = self.fzf_calls()
        self.assertTrue(any("feature:alpha" in row for row in rows))
        self.assertFalse(os.path.exists(self.gh_log))

    def test_tui_start_never_spawns_gh(self):
        self.start()
        self.assertFalse(os.path.exists(self.gh_log))
        _, rows = self.fzf_calls()
        self.assertTrue(any("feature:alpha" in row for row in rows))

    def test_tui_without_a_state_tree_errors_without_gh(self):
        empty = os.path.join(self.root, "empty")
        os.makedirs(empty)
        os.chmod(empty, 0o700)
        result = subprocess.run(
            [sys.executable, CLI, "tui"], cwd=empty, capture_output=True,
            text=True, env=self.env(empty, tui_state=False),
            stdin=subprocess.DEVNULL,
        )
        self.assertEqual(result.returncode, 1)
        self.assertIn("no state tree", result.stderr)
        self.assertFalse(os.path.exists(self.gh_log))

    def test_a_tick_republishes_edited_rows_without_a_restart(self):
        self.start()
        previous = sdlc_issues.tui_state_signature(self.tree)
        feature(
            self.tree, "alpha", "Alpha edited", "active",
            targets=("design:one", "design:two"),
            principles={"principle:files-are-the-record": "abc123"},
            intent="Alpha intent line.", delta="Alpha delta line.",
        )
        scan, changed = sdlc_issues.tui_state_tick(self.tui, previous)
        self.assertTrue(changed)
        self.assertNotEqual(scan, previous)
        self.assertIn("Alpha edited", self.state_text("list"))
        self.assertFalse(os.path.exists(self.gh_log))

    def test_watch_picks_up_an_edit_without_a_restart(self):
        self.start()
        old = sdlc_issues.TUI_WATCH_INTERVAL
        sdlc_issues.TUI_WATCH_INTERVAL = 0.02
        self.addCleanup(setattr, sdlc_issues, "TUI_WATCH_INTERVAL", old)
        stop = threading.Event()
        watcher = threading.Thread(
            target=sdlc_issues.tui_state_watch, args=(self.tui, stop))
        watcher.start()
        try:
            time.sleep(0.05)
            feature(self.tree, "alpha", "Alpha watched", "active")
            deadline = time.time() + 5
            while time.time() < deadline:
                if "Alpha watched" in self.state_text("list"):
                    break
                time.sleep(0.02)
            self.assertIn("Alpha watched", self.state_text("list"))
        finally:
            stop.set()
            watcher.join(timeout=2)
        self.assertFalse(os.path.exists(self.gh_log))

    def test_tui_refuses_a_shared_state_dir(self):
        os.chmod(self.tui, 0o755)
        self.addCleanup(os.chmod, self.tui, 0o700)
        result = self.run_cli("tui", "--state", self.tree)
        self.assertEqual(result.returncode, 1)
        self.assertIn("owner-only", result.stderr)

    def test_help_does_not_advertise_the_callback_protocol(self):
        self.assertNotIn("_tui", self.run_cli("--help").stdout)
