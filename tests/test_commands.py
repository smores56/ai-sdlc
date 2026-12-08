import json
import os
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

import sdlc_commands  # noqa: E402


class RootFromEnvironmentTest(unittest.TestCase):
    """`check`, `verify` and `dream` take `--root` or `$AI_SDLC_STATE`."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = self.tmp.name
        self.write("flow.toml", "[repos]\n")
        self.write("features/aaa/feature.md", '+++\ntitle = "aaa"\n+++\n\nBody.\n')
        self.write("features/aaa/state.json", json.dumps({"status": "active"}))

    def write(self, rel, text):
        path = os.path.join(self.root, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(text)

    def test_check_reads_the_named_tree_without_root(self):
        # The fixture's one finding is the point: the command must exit with a
        # count of findings, not raise on the missing --root.
        with mock.patch.dict(os.environ, {"AI_SDLC_STATE": self.root}):
            self.assertEqual(sdlc_commands.main(["check"]), 1)

    def test_an_explicit_root_still_wins(self):
        self.assertEqual(sdlc_commands.main(["check", "--root", self.root]), 1)


class PruneCommandTest(unittest.TestCase):
    """`prune` resolves the tree like the others, and deletes an abandoned feature."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = self.tmp.name
        self.write("flow.toml", "[repos]\n")
        self.write("notes/imported.md", "Imported.\n")
        self.write("features/gone/feature.md",
                   '+++\ntitle = "Gone"\nstatus = "abandoned"\n'
                   'lands = { files = ["notes/imported.md"] }\n+++\n\nGone.\n')
        self.git("init", "-q")
        self.git("add", "-A")
        self.git("commit", "-qm", "state")

    def write(self, rel, text):
        path = os.path.join(self.root, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(text)

    def git(self, *args):
        env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t",
                   GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@t")
        subprocess.run(["git", "-C", self.root, *args], check=True, env=env,
                       capture_output=True, text=True)

    def assert_pruned(self):
        self.assertFalse(os.path.exists(os.path.join(self.root, "features", "gone")))

    def test_prune_reads_the_named_tree_without_root(self):
        with mock.patch.dict(os.environ, {"AI_SDLC_STATE": self.root}):
            self.assertEqual(sdlc_commands.main(["prune", "gone"]), 0)
        self.assert_pruned()

    def test_prune_takes_the_root_flag(self):
        self.assertEqual(sdlc_commands.main(["prune", "gone", "--root", self.root]), 0)
        self.assert_pruned()


if __name__ == "__main__":
    unittest.main()
