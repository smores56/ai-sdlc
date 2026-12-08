import json
import os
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


if __name__ == "__main__":
    unittest.main()
