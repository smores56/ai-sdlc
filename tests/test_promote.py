"""`sdlc promote` is the only path that moves a proposal into principles/."""

import os
import subprocess
import sys
import tempfile
import unittest

MODULE_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, MODULE_DIR)

import sdlc_check as flow  # noqa: E402
import sdlc_commands  # noqa: E402


def git(repo, *args):
    env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t",
               GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@t")
    return subprocess.run(["git", "-C", repo, *args], check=True, env=env,
                          capture_output=True, text=True).stdout.strip()


PROPOSAL = '+++\ntitle = "Lighter"\n+++\n\nFewer files.\n'
DESIGN = '''+++
title = "Service"
state = "current"
scope = ["code:**"]
principles = { "principle:files" = "%(pin)s" }

[[claims]]
id="C1"
text = "port"
check = { kind = "file", path = "code:app.py" }
+++

Body.
'''


class PromoteTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = self.tmp.name
        self.state = os.path.join(self.base, "state")
        self.code = os.path.join(self.base, "code")
        os.makedirs(os.path.join(self.state, "principles", "files"))
        os.makedirs(os.path.join(self.state, "principles", "proposed"))
        os.makedirs(os.path.join(self.state, "designs", "svc"))
        os.makedirs(self.code)
        with open(os.path.join(self.code, "app.py"), "w") as handle:
            handle.write("PORT = 8080\n")
        git(self.code, "init", "-q")
        git(self.code, "add", "-A")
        git(self.code, "commit", "-qm", "base")
        self.write("flow.toml", '[repos]\ncode = "../code"\n')
        self.write("principles/files/principle.md", '+++\ntitle = "Files"\n+++\n\nBody.\n')
        pin = flow.blob(os.path.join(self.state, "principles", "files", "principle.md"))
        self.write("designs/svc/design.md", DESIGN % {"pin": pin})
        self.write("principles/proposed/lighter.md", PROPOSAL)
        git(self.state, "init", "-q")
        git(self.state, "add", "-A")
        git(self.state, "commit", "-qm", "state")

    def write(self, rel, text):
        path = os.path.join(self.state, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(text)

    def read(self, rel):
        with open(os.path.join(self.state, rel), encoding="utf-8") as handle:
            return handle.read()

    def test_promote_moves_the_proposal_and_drops_the_proposal_file(self):
        self.assertEqual(sdlc_commands.main(
            ["promote", "lighter", "--root", self.state]), 0)
        self.assertTrue(os.path.isfile(
            os.path.join(self.state, "principles", "lighter", "principle.md")))
        self.assertFalse(os.path.exists(
            os.path.join(self.state, "principles", "proposed", "lighter.md")))

    def test_promote_repoints_every_pin_of_the_replaced_principle(self):
        self.write("principles/proposed/lighter.md",
                   '+++\ntitle = "Files"\nreplaces = "principles/files/principle.md"\n+++\n\n'
                   'Fewer files.\n')
        self.assertEqual(sdlc_commands.main(
            ["promote", "lighter", "--root", self.state]), 0)
        merged = self.read("principles/files/principle.md")
        self.assertIn("Fewer files.", merged)
        nodes, _ = flow.load(self.state)
        pin = nodes["design:svc"].data["principles"]["principle:files"]
        self.assertEqual(pin, flow.blob(
            os.path.join(self.state, "principles", "files", "principle.md")))
        self.assertFalse(os.path.exists(
            os.path.join(self.state, "principles", "lighter", "principle.md")))

    def test_a_missing_proposal_is_refused(self):
        self.assertNotEqual(sdlc_commands.main(
            ["promote", "nope", "--root", self.state]), 0)


if __name__ == "__main__":
    unittest.main()
