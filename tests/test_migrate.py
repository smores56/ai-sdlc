"""Tests for `sdlc migrate`: the old flat layout into directory nodes."""

import contextlib
import io
import json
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


PRINCIPLE = """+++
id = "principle:files"
title = "Files are the record"
+++

Body.
"""

DESIGN = """+++
id = "design:svc"
title = "Service"
state = "current"
scope = ["code:**"]
verified = { at = "2026-12-01", commits = { "code" = "abc123" } }
principles = { "principle:files" = "%(pin)s" }

[[claims]]
id = "C1"
text = "The port is 8080"
check = { kind = "grep", pattern = "8080", path = "code:app.py" }

[[claims]]
id = "C2"
text = "The fast path exists"
check = { kind = "file", path = "code:fast.py" }
+++

The service.
"""

DECISION = """+++
id = "decision:use-files"
title = "Use files"
status = "accepted"
date = "2026-12-01"
justifies = ["design:svc#C1", "design:svc#C2"]
principles = { "principle:files" = "%(pin)s" }
+++

Reason.
"""

FEATURE = """+++
id = "feature:fast"
title = "Fast path"
status = "active"
opened = "2026-12-02"
targets = ["design:svc"]
approval = { at = "2026-12-07T12:00:00+00:00" }
+++

Delta.
"""

TASK = """+++
id = "task:do"
title = "Do the thing"
status = "done"
feature = "feature:fast"
+++
Verify: line one
    line two
    line three
"""

IDEA = """+++
id = "idea:drill"
title = "Automate the drill"
status = "open"
opened = "2026-12-06"
next = "spike"
+++

## Question

Can it run unattended?

## What would kill it

It needs a human.
"""


class OldTree:
    """A committed state tree in the pre-migration layout."""

    def __init__(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = self.tmp.name
        self.root = os.path.join(self.base, "state")
        self.write("flow.toml", '[repos]\ncode = "../code"\n')
        self.write("principles/00-files.md", PRINCIPLE)
        self.pin = flow.blob(os.path.join(self.root, "principles", "00-files.md"))
        self.write("designs/svc-old.md", DESIGN % {"pin": self.pin})
        self.write("decisions/use-old.md", DECISION % {"pin": self.pin})
        self.write("features/fast/feature.md", FEATURE)
        self.write("features/fast/tasks/01-do.md", TASK)
        self.write("ideas/drill/idea.md", IDEA)
        git(self.root, "init", "-q")
        git(self.root, "add", "-A")
        git(self.root, "commit", "-qm", "old layout")

    def write(self, rel, text):
        path = os.path.join(self.root, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(text)

    def read(self, rel):
        with open(os.path.join(self.root, rel), encoding="utf-8") as handle:
            return handle.read()

    def close(self):
        self.tmp.cleanup()


def run(argv):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = sdlc_commands.main(argv)
    return code, out.getvalue(), err.getvalue()


class StampLayoutTest(unittest.TestCase):
    def test_stamp_writes_state_json_beside_a_directory_design(self):
        with tempfile.TemporaryDirectory() as base:
            state = os.path.join(base, "state")
            code = os.path.join(base, "code")
            for path in (state, code):
                os.makedirs(path)
            with open(os.path.join(code, "app.py"), "w") as handle:
                handle.write("PORT = 8080\n")
            git(code, "init", "-q")
            git(code, "add", "-A")
            git(code, "commit", "-qm", "baseline")
            design = os.path.join(state, "designs", "svc", "design.md")
            os.makedirs(os.path.dirname(design))
            with open(os.path.join(state, "flow.toml"), "w") as handle:
                handle.write('[repos]\ncode = "../code"\n')
            with open(design, "w") as handle:
                handle.write("\n".join([
                    "+++", 'title = "Service"', 'state = "current"',
                    'scope = ["code:**"]', "", "[[claims]]", 'id="C1"',
                    'text = "port"',
                    'check = { kind = "file", path = "code:app.py" }',
                    "+++", "", "Body.", ""]))
            git(state, "init", "-q")
            git(state, "add", "-A")
            git(state, "commit", "-qm", "state")
            cfg = flow.config(state)
            nodes, _ = flow.load(state)
            found, _ = flow.dream(state, cfg, nodes)
            stamped, why = flow.stamp(state, cfg, nodes,
                                      flow.verify(state, cfg, nodes), found)
            self.assertEqual((stamped, why), (["design:svc"], []))
            with open(os.path.join(state, "designs", "svc", "state.json")) as handle:
                verified = json.load(handle)["verified"]
            self.assertEqual(verified["commits"],
                             {"code": git(code, "rev-parse", "--short", "HEAD")})


class MigrateTest(unittest.TestCase):
    def setUp(self):
        self.tree = OldTree()
        self.addCleanup(self.tree.close)
        self.root = self.tree.root

    def migrate(self):
        return run(["migrate", "--root", self.root])

    def test_moves_every_kind_to_directory_nodes(self):
        code, out, err = self.migrate()
        self.assertEqual(code, 0, err)
        self.assertIn("migrated 6 nodes", out)
        for rel in ("principles/00-files.md", "designs/svc-old.md",
                    "decisions/use-old.md", "features/fast/tasks/01-do.md"):
            self.assertFalse(os.path.exists(os.path.join(self.root, rel)), rel)
        for rel in ("principles/files/principle.md",
                    "designs/svc/design.md",
                    "designs/svc/decisions/use-files/decision.md",
                    "features/fast/feature.md",
                    "features/fast/tasks/do/task.md",
                    "ideas/drill/idea.md"):
            self.assertTrue(os.path.exists(os.path.join(self.root, rel)), rel)
        nodes, findings = flow.load(self.root)
        self.assertEqual(findings, [])
        self.assertEqual(sorted(nodes), [
            "decision:use-files", "design:svc", "feature:fast",
            "idea:drill", "principle:files", "task:do",
        ])

    def test_removes_the_node_id_and_keeps_claim_ids(self):
        self.migrate()
        self.assertNotIn("id = ", self.tree.read("designs/svc/design.md"))
        self.assertIn("id=", self.tree.read("designs/svc/design.md"))
        for base, _, names in os.walk(self.root):
            for name in names:
                if name.endswith(".md"):
                    text = flow.read(os.path.join(base, name))
                    self.assertNotIn("\nid = ", "\n" + text, name)

    def test_moves_tool_state_into_state_json(self):
        self.migrate()
        design = json.loads(self.tree.read("designs/svc/state.json"))
        self.assertEqual(design["verified"],
                         {"at": "2026-12-01", "commits": {"code": "abc123"}})
        task = json.loads(self.tree.read("features/fast/tasks/do/state.json"))
        self.assertEqual(task["status"], "done")
        decision = json.loads(
            self.tree.read("designs/svc/decisions/use-files/state.json"))
        self.assertEqual(decision["status"], "accepted")
        feature = json.loads(self.tree.read("features/fast/state.json"))
        self.assertEqual(feature["status"], "active")
        self.assertNotIn("verified =", self.tree.read("designs/svc/design.md"))
        self.assertNotIn("status =", self.tree.read("features/fast/feature.md"))

    def test_approval_becomes_a_sha_over_the_migrated_prose(self):
        self.migrate()
        feature = json.loads(self.tree.read("features/fast/state.json"))
        approval = feature["approval"]
        self.assertEqual(approval["at"], "2026-12-07T12:00:00+00:00")
        self.assertTrue(flow.valid_approval(approval))
        self.assertEqual(approval["sha"],
                         flow.approval_sha(os.path.join(
                             self.root, "features", "fast", "feature.md")))

    def test_decision_justifies_claim_ids_only(self):
        self.migrate()
        nodes, _ = flow.load(self.root)
        self.assertEqual(nodes["decision:use-files"].data["justifies"],
                         ["C1", "C2"])
        self.assertEqual(
            nodes["decision:use-files"].path,
            os.path.join(self.root, "designs", "svc", "decisions",
                         "use-files", "decision.md"))

    def test_task_verify_moves_to_a_frontmatter_string(self):
        self.migrate()
        text = self.tree.read("features/fast/tasks/do/task.md")
        self.assertIn('verify = """', text)
        nodes, _ = flow.load(self.root)
        self.assertEqual(nodes["task:do"].data["verify"],
                         "line one\n    line two\n    line three")

    def test_migrated_tree_passes_check_and_stamp_targets_state_json(self):
        self.migrate()
        self.assertEqual(flow.main(["--root", self.root, "check"]), 0)
        self.assertEqual(
            flow.state_file(os.path.join(self.root, "designs", "svc", "design.md")),
            os.path.join(self.root, "designs", "svc", "state.json"))

    def test_a_second_migrate_is_refused(self):
        self.assertEqual(self.migrate()[0], 0)
        code, _, err = self.migrate()
        self.assertEqual(code, 1)
        self.assertIn("already migrated", err)

    def test_a_dirty_tree_is_refused(self):
        with open(os.path.join(self.root, "features", "fast", "feature.md"),
                  "a", encoding="utf-8") as handle:
            handle.write("\n")
        code, _, err = self.migrate()
        self.assertEqual(code, 1)
        self.assertIn("dirty", err)

    def test_a_decision_over_two_designs_names_them(self):
        self.tree.write("decisions/use-old.md", (DECISION % {"pin": self.tree.pin})
                        .replace('"design:svc#C2"', '"design:other#C2"'))
        git(self.root, "add", "-A")
        git(self.root, "commit", "-qm", "two designs")
        code, _, err = self.migrate()
        self.assertEqual(code, 1)
        self.assertIn("design:svc", err)
        self.assertIn("design:other", err)


if __name__ == "__main__":
    unittest.main()
