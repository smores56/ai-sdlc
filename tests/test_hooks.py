"""Tests for the pre-commit gate and its installer."""

import os
import json
import subprocess
import sys
import tempfile
import unittest

MODULE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, MODULE_DIR)

import sdlc_check as flow  # noqa: E402

PRINCIPLE = '+++\nid = "principle:p"\ntitle = "P"\n+++\n\nBody.\n'


def git(repo, *args, check=True, extra_env=None):
    env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t",
               GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@t")
    env.update(extra_env or {})
    return subprocess.run(["git", "-C", repo, *args], env=env, check=check,
                          capture_output=True, text=True)


class HookTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = os.path.join(self.tmp.name, "state")
        os.makedirs(os.path.join(self.state, "principles"))
        os.makedirs(os.path.join(self.state, "designs"))
        self.write("flow.toml", '[repos]\ntool = "%s"\nwork = "%s"\n[dream]\ngrace_hours = 0\n'
                   % (MODULE_DIR, os.path.join(self.tmp.name, "work")))
        # A scope repo the stamp freezes must be clean; the tool checkout is not.
        self.work = os.path.join(self.tmp.name, "work")
        os.makedirs(self.work)
        with open(os.path.join(self.work, "app.py"), "w", encoding="utf-8") as handle:
            handle.write("PORT = 8080\n")
        git(self.work, "init", "-q")
        git(self.work, "add", "-A")
        git(self.work, "commit", "-qm", "base")

        self.write("principles/p.md", PRINCIPLE)
        self.write("designs/d.md", self.design())

        git(self.state, "init", "-q")
        git(self.state, "add", "-A")
        git(self.state, "commit", "-qm", "state")
        installed = subprocess.run(["sh", os.path.join(MODULE_DIR, "hooks", "install.sh"),
                                    self.state], capture_output=True, text=True)
        self.assertEqual(installed.returncode, 0, installed.stderr)

    def design(self, verified=True):
        pin = flow.blob(os.path.join(self.state, "principles", "p.md"))
        head = git(self.work, "rev-parse", "HEAD").stdout.strip()
        lines = ["+++", 'id = "design:d"', 'title = "D"', 'state = "current"',
                 'scope = ["work:app.py"]']
        if verified:
            lines.append('verified = { at = "2026-12-06", commits = { work = "%s" } }'
                         % head)
        lines += ['principles = { "principle:p" = "%s" }' % pin,
                  "", "[[claims]]", 'id = "C1"', 'text = "one parser"',
                  'check = { kind = "grep", pattern = "def load\\\\(", path = "tool:sdlc_check.py" }',
                  "+++", "", "Body.", ""]
        return "\n".join(lines)

    def write(self, rel, text):
        path = os.path.join(self.state, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(text)

    def commit(self, message, git_dir=None):
        extra = {"GIT_DIR": git_dir} if git_dir else None
        git(self.state, "add", "-A", extra_env=extra)
        return git(self.state, "commit", "-qm", message, check=False, extra_env=extra)

    def test_a_principle_edit_is_refused_by_the_pin(self):
        self.write("principles/p.md", PRINCIPLE + "\nMore.\n")
        result = self.commit("edit principle")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("pin-drift", result.stderr)
        self.assertIn("principle", result.stderr)

    def test_a_proposal_is_allowed(self):
        self.write("principles/proposed/lighter.md", PRINCIPLE)
        self.assertEqual(self.commit("propose").returncode, 0)

    def test_a_broken_graph_is_refused(self):
        self.write("decisions/bad.md", '+++\nid = "decision:bad"\ntitle = "B"\n'
                                        'status = "accepted"\n'
                                        'justifies = ["design:nope#C1"]\n+++\n')
        result = self.commit("broken")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("decision-dangling", result.stderr)

    def test_a_clean_commit_stamps_the_design(self):
        self.write("notes.md", "notes\n")
        self.assertEqual(self.commit("notes").returncode, 0)
        shown = git(self.state, "show", "HEAD:designs/d.json").stdout
        state = json.loads(shown)
        self.assertIn("at", state["verified"])
        self.assertEqual(state["verified"]["commits"].keys(), {"work"})

    def test_stamp_records_the_scope_commit_under_the_hooks_git_dir(self):
        self.write("designs/d.md", self.design(verified=False))
        work_head = git(self.work, "rev-parse", "HEAD").stdout.strip()
        state_head = git(self.state, "rev-parse", "HEAD").stdout.strip()
        result = self.commit("notes", git_dir=os.path.join(self.state, ".git"))
        self.assertEqual(result.returncode, 0, result.stderr)
        shown = json.loads(git(self.state, "show", "HEAD:designs/d.json").stdout)
        self.assertEqual(shown["verified"]["commits"]["work"], work_head)
        self.assertNotEqual(shown["verified"]["commits"]["work"], state_head)

    def test_installer_refuses_a_non_state_directory(self):
        result = subprocess.run(["sh", os.path.join(MODULE_DIR, "hooks", "install.sh"),
                                 self.tmp.name], capture_output=True, text=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("flow.toml", result.stderr)


class WorktreeHookTest(unittest.TestCase):
    """A state worktree resolves the tool beside the main checkout, not its own parent."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.tool = os.path.join(self.tmp.name, "tool")
        os.symlink(MODULE_DIR, self.tool)
        self.state = os.path.join(self.tmp.name, "state")
        os.makedirs(self.state)
        with open(os.path.join(self.state, "flow.toml"), "w", encoding="utf-8") as handle:
            handle.write('[repos]\ntool = "../tool"\n[dream]\ngrace_hours = 0\n')
        git(self.state, "init", "-q")
        git(self.state, "add", "-A")
        git(self.state, "commit", "-qm", "state")
        installed = subprocess.run(["sh", os.path.join(MODULE_DIR, "hooks", "install.sh"),
                                    self.state], capture_output=True, text=True)
        self.assertEqual(installed.returncode, 0, installed.stderr)
        self.worktree = os.path.join(self.state, ".worktrees", "w")
        git(self.state, "worktree", "add", "-q", self.worktree, "-b", "w")

    def test_a_worktree_commit_resolves_the_sibling_tool(self):
        with open(os.path.join(self.worktree, "notes.md"), "w", encoding="utf-8") as handle:
            handle.write("notes\n")
        git(self.worktree, "add", "-A")
        result = git(self.worktree, "commit", "-qm", "notes", check=False)
        self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    unittest.main()
