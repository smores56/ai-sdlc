"""`next` orders the tree by approval and priority, never by the alphabet."""

import json
import os
import sys
import tempfile
import unittest

MODULE_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, MODULE_DIR)

import sdlc_check  # noqa: E402
import sdlc_commands  # noqa: E402


def node(slug, status="active", approval=None, priority=None):
    data = {"status": status}
    if approval is not None:
        data["approval"] = approval
    if priority is not None:
        data["priority"] = priority
    return sdlc_check.Node("feature:" + slug, "feature", "/tmp/%s.md" % slug, data, "")


APPROVED_EARLY = {"at": "2026-01-01T00:00:00+00:00", "sha": "a" * 64}
APPROVED_LATE = {"at": "2026-02-01T00:00:00+00:00", "sha": "b" * 64}


class PickNextTest(unittest.TestCase):
    def pick(self, *nodes):
        found = sdlc_commands.pick_next({item.id: item for item in nodes})
        return found.id if found else None

    def test_an_unapproved_feature_is_never_next(self):
        self.assertEqual(self.pick(node("a"), node("b", approval=APPROVED_EARLY)), "feature:b")

    def test_a_finished_feature_is_never_next(self):
        self.assertEqual(
            self.pick(node("a", status="done", approval=APPROVED_EARLY),
                      node("b", approval=APPROVED_LATE)),
            "feature:b")

    def test_higher_priority_wins(self):
        self.assertEqual(
            self.pick(node("a", approval=APPROVED_EARLY, priority=2),
                      node("b", approval=APPROVED_LATE)),
            "feature:a")

    def test_ties_are_broken_by_the_older_approval(self):
        self.assertEqual(
            self.pick(node("a", approval=APPROVED_LATE),
                      node("b", approval=APPROVED_EARLY)),
            "feature:b")

    def test_a_non_integer_priority_is_ignored(self):
        bogus = node("a", approval=APPROVED_LATE)
        bogus.data["priority"] = "high"
        self.assertEqual(self.pick(bogus, node("b", approval=APPROVED_EARLY)), "feature:b")

    def test_no_approved_feature_has_no_next(self):
        self.assertIsNone(self.pick(node("a"), node("b", status="done")))


class NextCliTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = self.tmp.name
        self.write("flow.toml", "[repos]\n")
        self.write_feature("aaa")
        self.write_feature("zzz", priority=1)
        self.write("features/zzz/tasks/do/task.md",
                   '+++\ntitle = "work"\nverify = "true"\n+++\n\nDo it.\n')
        self.write_state("features/zzz/tasks/do/state.json", {"status": "todo"})
        # The approval covers the prose and every task, so it is computed last.
        self.write_state("features/zzz/state.json", {
            "status": "active",
            "priority": 1,
            "approval": {
                "at": "2026-01-01T00:00:00+00:00",
                "sha": sdlc_check.approval_sha(
                    os.path.join(self.root, "features", "zzz", "feature.md")),
            },
        })

    def write(self, rel, text):
        path = os.path.join(self.root, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(text)

    def write_state(self, rel, state):
        self.write(rel, json.dumps(state))

    def write_feature(self, slug, priority=None):
        self.write("features/%s/feature.md" % slug,
                   '+++\ntitle = "%s"\n+++\n\nBody.\n' % slug)
        state = {"status": "active"}
        if priority is not None:
            state["priority"] = priority
        self.write_state("features/%s/state.json" % slug, state)

    def test_an_unapproved_feature_does_not_block_next(self):
        code = sdlc_commands.main(["next", "--root", self.root])
        self.assertEqual(code, 0)

    def test_the_approved_feature_is_the_one_reported(self):
        nodes, findings = sdlc_check.load(self.root)
        self.assertFalse([item for item in findings if item.level == "error"])
        self.assertEqual(sdlc_commands.pick_next(nodes).id, "feature:zzz")


if __name__ == "__main__":
    unittest.main()
