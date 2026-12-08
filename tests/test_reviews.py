"""`sdlc review` writes revdiff notes into the state tree and commits them."""
import json
import os
import subprocess
import sys
import tempfile
import unittest

import support

COMMANDS = os.path.join(support.MODULE_DIR, "sdlc_commands.py")

FAKE_REVDIFF = '''#!{python}
import json, os, sys

state = os.environ["FAKE_GH_STATE"]
args = sys.argv[1:]
with open(os.path.join(state, "revdiff.jsonl"), "a") as fh:
    fh.write(json.dumps(args) + "\\n")
source = sys.stdin.read()
with open(os.path.join(state, "reviewed-body.md"), "w") as fh:
    fh.write(source)
with open(os.path.join(state, "revdiff-env.json"), "w") as fh:
    json.dump({"REVDIFF_OUTPUT": os.environ.get("REVDIFF_OUTPUT")}, fh)
path = os.path.join(state, "revdiff-export.md")
if os.path.exists(path):
    with open(path) as fh:
        sys.stdout.write(fh.read())
'''


BODY = "## Intent\n\nDo the thing.\n\n## Delta\n\nMore."
EXPORT = "## state-hooks.md:3 ( )\nTighten this.\n"


def write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as handle:
        handle.write(text)
    return path


class ReviewTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = self.tmp.name
        self.tree = os.path.join(self.root, "tree")
        self.state = os.path.join(self.root, "fake")
        self.bin = os.path.join(self.root, "bin")
        os.makedirs(self.state)
        os.makedirs(self.bin)
        write(os.path.join(self.tree, "flow.toml"), "[repos]\n")
        self.feature = write(
            os.path.join(self.tree, "features", "state-hooks", "feature.md"),
            '+++\n'
            'id = "feature:state-hooks"\n'
            'title = "Fast path"\n'
            'status = "active"\n'
            '+++\n\n'
            '%s\n' % BODY,
        )
        support.write_script(self.bin, "revdiff", FAKE_REVDIFF)
        self.git("init", "-q")
        self.git("config", "user.email", "sam@example.com")
        self.git("config", "user.name", "Sam")
        self.git("add", "-A")
        self.git("commit", "-qm", "state")

    def git(self, *args):
        proc = subprocess.run(
            ["git", "-C", self.tree, *args], capture_output=True, text=True
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return proc.stdout

    def serve(self, name, payload):
        write(os.path.join(self.state, name), payload)

    def export(self, text=EXPORT):
        self.serve("revdiff-export.md", text)

    def review_paths(self, tree=None):
        directory = os.path.join(tree or self.tree, "features", "state-hooks", "reviews")
        if not os.path.isdir(directory):
            return []
        return [
            os.path.join(directory, name)
            for name in sorted(os.listdir(directory))
            if name.endswith(".md")
        ]

    def head(self):
        return self.git("rev-parse", "HEAD").strip()

    def run_sdlc(self, *args):
        env = dict(os.environ)
        env["PATH"] = self.bin + os.pathsep + env.get("PATH", "")
        env["FAKE_GH_STATE"] = self.state
        env.pop("AI_SDLC_STATE", None)
        return subprocess.run(
            [sys.executable, COMMANDS, *args],
            capture_output=True,
            text=True,
            env=env,
            stdin=subprocess.DEVNULL,
        )

    def recorded(self, name):
        path = os.path.join(self.state, name)
        if not os.path.exists(path):
            return []
        with open(path) as handle:
            return [json.loads(line) for line in handle if line.strip()]

    def test_notes_are_written_and_committed(self):
        self.export()
        out = self.run_sdlc("review", "feature:state-hooks", "--root", self.tree)
        self.assertEqual(out.returncode, 0, out.stderr)
        paths = self.review_paths()
        self.assertEqual(len(paths), 1)
        with open(paths[0]) as handle:
            content = handle.read()
        self.assertIn("## Review — feature:state-hooks Fast path", content)
        self.assertIn("design sha256:", content)
        self.assertIn("> Do the thing.", content)
        self.assertIn("Tighten this.", content)
        self.assertEqual(out.stdout.strip().splitlines()[0], "wrote %s" % paths[0])
        stamp = os.path.splitext(os.path.basename(paths[0]))[0]
        self.assertEqual(
            self.git("log", "-1", "--format=%s").strip(),
            "docs(reviews): state-hooks %s" % stamp,
        )
        names = self.git("show", "--name-only", "--format=", "HEAD").splitlines()
        self.assertIn(
            os.path.relpath(paths[0], self.tree), names
        )
        self.assertEqual(self.git("status", "--porcelain"), "")

    def test_hands_the_body_prose_to_revdiff(self):
        self.export()
        self.run_sdlc("review", "state-hooks", "--root", self.tree)
        args = self.recorded("revdiff.jsonl")[0]
        self.assertIn("--stdin", args)
        self.assertIn("--no-tree", args)
        self.assertIn("--wrap", args)
        self.assertEqual(args[args.index("--stdin-name") + 1], "state-hooks.md")
        with open(os.path.join(self.state, "reviewed-body.md")) as handle:
            self.assertEqual(handle.read(), BODY)
        with open(os.path.join(self.state, "revdiff-env.json")) as handle:
            self.assertIsNone(json.load(handle)["REVDIFF_OUTPUT"])

    def test_no_notes_writes_nothing_and_does_not_commit(self):
        before = self.head()
        out = self.run_sdlc("review", "feature:state-hooks", "--root", self.tree)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("no review notes", out.stdout)
        self.assertEqual(self.review_paths(), [])
        self.assertEqual(self.head(), before)

    def test_dry_run_prints_without_writing(self):
        self.export()
        before = self.head()
        out = self.run_sdlc(
            "review", "feature:state-hooks", "--root", self.tree, "--dry-run"
        )
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("> Do the thing.", out.stdout)
        self.assertIn("Tighten this.", out.stdout)
        self.assertEqual(self.review_paths(), [])
        self.assertEqual(self.head(), before)

    def test_refuses_anchors_when_the_body_parsed_as_a_diff(self):
        self.export("## foo.go:1 (-)\nwhy?\n")
        before = self.head()
        out = self.run_sdlc("review", "feature:state-hooks", "--root", self.tree)
        self.assertNotEqual(out.returncode, 0)
        self.assertIn("parsed as a diff", out.stderr)
        self.assertEqual(self.review_paths(), [])
        self.assertEqual(self.head(), before)

    def test_a_state_root_that_is_not_a_git_repo_is_a_cli_error(self):
        bare = os.path.join(self.root, "bare")
        write(os.path.join(bare, "flow.toml"), "[repos]\n")
        write(
            os.path.join(bare, "features", "state-hooks", "feature.md"),
            '+++\n'
            'id = "feature:state-hooks"\n'
            'title = "Fast path"\n'
            'status = "active"\n'
            '+++\n\n'
            '%s\n' % BODY,
        )
        self.export()
        out = self.run_sdlc("review", "feature:state-hooks", "--root", bare)
        self.assertEqual(out.returncode, 1)
        self.assertIn("not a git repository", out.stderr)
        self.assertEqual(self.review_paths(bare), [])

    def test_show_lists_the_review_files(self):
        self.export()
        self.run_sdlc("review", "feature:state-hooks", "--root", self.tree)
        path = self.review_paths()[0]
        stamp = os.path.splitext(os.path.basename(path))[0]
        out = self.run_sdlc("show", "feature:state-hooks", "--root", self.tree)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("--- reviews ---", out.stdout)
        self.assertIn(path, out.stdout)
        self.assertIn(stamp, out.stdout)
        self.assertIn("## Review — feature:state-hooks", out.stdout)

    def test_show_prints_full_notes_only_with_reviews(self):
        self.export()
        self.run_sdlc("review", "feature:state-hooks", "--root", self.tree)
        plain = self.run_sdlc("show", "feature:state-hooks", "--root", self.tree)
        self.assertNotIn("Tighten this.", plain.stdout)
        full = self.run_sdlc(
            "show", "feature:state-hooks", "--root", self.tree, "--reviews"
        )
        self.assertIn("Tighten this.", full.stdout)

    def test_deleting_a_review_removes_it_from_show(self):
        self.export()
        self.run_sdlc("review", "feature:state-hooks", "--root", self.tree)
        path = self.review_paths()[0]
        os.unlink(path)
        out = self.run_sdlc("show", "feature:state-hooks", "--root", self.tree)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertNotIn(path, out.stdout)
        self.assertIn("(no reviews)", out.stdout)

    def test_help_has_no_comment_command(self):
        out = self.run_sdlc("--help")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertNotIn("comment", out.stdout)


if __name__ == "__main__":
    unittest.main()
