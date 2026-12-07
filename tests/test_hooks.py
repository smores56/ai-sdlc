"""Tests for the pre-commit gate and its installer."""

import os
import subprocess
import sys
import tempfile
import unittest

MODULE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, MODULE_DIR)

import flow  # noqa: E402

PRINCIPLE = '+++\nid = "principle:p"\ntitle = "P"\n+++\n\nBody.\n'


def git(repo, *args, check=True):
    env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t",
               GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@t")
    return subprocess.run(["git", "-C", repo, *args], env=env, check=check,
                          capture_output=True, text=True)


class HookTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = os.path.join(self.tmp.name, "state")
        os.makedirs(os.path.join(self.state, "principles"))
        os.makedirs(os.path.join(self.state, "designs"))
        self.write("flow.toml", '[repos]\ntool = "%s"\n[dream]\ngrace_hours = 0\n' % MODULE_DIR)
        self.write("principles/p.md", PRINCIPLE)
        pin = flow.blob(os.path.join(self.state, "principles", "p.md"))
        head = git(MODULE_DIR, "rev-parse", "--short", "HEAD").stdout.strip()
        self.write("designs/d.md", "\n".join([
            "+++", 'id = "design:d"', 'title = "D"', 'state = "current"',
            'scope = ["tool:flow.py"]',
            'verified = { at = "2026-12-06", commits = { tool = "%s" } }' % head,
            'principles = { "principle:p" = "%s" }' % pin,
            "", "[[claims]]", 'id = "C1"', 'text = "one parser"',
            'check = { kind = "grep", pattern = "def load\\\\(", path = "tool:flow.py" }',
            "+++", "", "Body.", ""]))
        git(self.state, "init", "-q")
        git(self.state, "add", "-A")
        git(self.state, "commit", "-qm", "state")
        installed = subprocess.run(["sh", os.path.join(MODULE_DIR, "hooks", "install.sh"),
                                    self.state], capture_output=True, text=True)
        self.assertEqual(installed.returncode, 0, installed.stderr)

    def write(self, rel, text):
        path = os.path.join(self.state, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(text)

    def commit(self, message):
        git(self.state, "add", "-A")
        return git(self.state, "commit", "-qm", message, check=False)

    def test_a_principle_edit_is_refused(self):
        self.write("principles/p.md", PRINCIPLE + "\nMore.\n")
        result = self.commit("edit principle")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("principles/proposed/", result.stderr)
        self.assertIn("principle", result.stderr)

    def test_a_proposal_is_allowed(self):
        self.write("principles/proposed/lighter.md", PRINCIPLE)
        self.assertEqual(self.commit("propose").returncode, 0)

    def test_a_broken_graph_is_refused(self):
        self.write("designs/bad.md", '+++\nid = "design:bad"\ntitle = "B"\n'
                                     'scope = ["tool:flow.py"]\n'
                                     'decisions = ["decision:nope"]\n'
                                     '\n[[claims]]\nid = "C1"\ntext = "t"\n'
                                     'check = { kind = "file", path = "tool:flow.py" }\n+++\n')
        result = self.commit("broken")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("dangling-ref", result.stderr)

    def test_a_clean_commit_stamps_the_design(self):
        self.write("notes.md", "notes\n")
        self.assertEqual(self.commit("notes").returncode, 0)
        shown = git(self.state, "show", "HEAD:designs/d.md").stdout
        self.assertIn("verified = { at = ", shown)
        self.assertIn("commits = {", shown)
        self.assertNotIn("commits = { }", shown)

    def test_installer_refuses_a_non_state_directory(self):
        result = subprocess.run(["sh", os.path.join(MODULE_DIR, "hooks", "install.sh"),
                                 self.tmp.name], capture_output=True, text=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("flow.toml", result.stderr)


if __name__ == "__main__":
    unittest.main()
