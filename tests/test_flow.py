"""Tests for the file-registry flow: check, verify, dream, stamp."""

import os
import subprocess
import sys
import tempfile
import unittest

MODULE_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, MODULE_DIR)

import flow  # noqa: E402

PRINCIPLE = """+++
id = "principle:files"
title = "Files are the record"
+++

Body.
"""

DECISION = """+++
id = "decision:use-files"
title = "Use files"
status = "accepted"
date = "2026-12-01"
affects = ["design:svc"]
principles = { "principle:files" = "%s" }
+++

Reason.
"""

DESIGN = """+++
id = "design:svc"
title = "Service"
state = "current"
scope = ["code:**"]
verified = { at = "2026-12-01", commits = { code = "%s" } }
principles = { "principle:files" = "%s" }
decisions = ["decision:use-files"]

[[claims]]
id = "C1"
text = "The port is 8080"
check = { kind = "grep", pattern = "8080", path = "code:app.py" }
+++

The service.
"""

FEATURE = """+++
id = "feature:fast"
title = "Fast path"
status = "active"
opened = "2026-12-02"
targets = ["design:svc"]
lands = { claims = ["design:svc#C2"] }
+++

Delta.
"""

FAST_CLAIM = """

[[claims]]
id = "C2"
text = "The fast path exists"
check = { kind = "file", path = "code:app.py" }
"""


def git(repo, *args):
    env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t",
               GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@t")
    return subprocess.run(["git", "-C", repo, *args], check=True, env=env,
                          capture_output=True, text=True).stdout.strip()


class Fixture:
    """A state checkout plus a code checkout with one verified commit."""

    def __init__(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = self.tmp.name
        self.state = os.path.join(self.base, "state")
        self.code = os.path.join(self.base, "code")
        self.write("state/flow.toml", '[repos]\ncode = "../code"\n')
        self.write("code/app.py", "PORT = 8080\n")
        git(self.code, "init", "-q")
        git(self.code, "add", "-A")
        git(self.code, "commit", "-qm", "baseline")
        self.sha = git(self.code, "rev-parse", "--short", "HEAD")
        self.write("state/principles/files.md", PRINCIPLE)
        self.pin = flow.blob(os.path.join(self.state, "principles", "files.md"))
        self.write("state/decisions/use-files.md", DECISION % self.pin)
        self.write("state/designs/svc.md", DESIGN % (self.sha, self.pin))
        self.write("state/features/fast/feature.md", FEATURE)

    def write(self, rel, text):
        path = os.path.join(self.base, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(text)

    def mark_done(self):
        path = os.path.join(self.state, "features", "fast", "feature.md")
        with open(path) as handle:
            text = handle.read()
        with open(path, "w") as handle:
            handle.write(text.replace('status = "active"', 'status = "done"'))

    def commit_code(self, text, message="change"):
        self.write("code/app.py", text)
        git(self.code, "add", "-A")
        git(self.code, "commit", "-qm", message)

    def nodes(self):
        return flow.load(self.state)[0]

    def cfg(self):
        return flow.config(self.state)

    def dream(self, nodes=None):
        return flow.dream(self.state, self.cfg(), nodes or self.nodes())[0]

    def codes(self):
        return sorted({item.code for item in self.dream()})

    def close(self):
        self.tmp.cleanup()


class FlowTest(unittest.TestCase):
    def setUp(self):
        self.f = Fixture()
        self.addCleanup(self.f.close)

    def test_clean_fixture_has_no_findings(self):
        self.assertEqual(self.f.codes(), [])

    def test_principle_edit_drifts_the_pin(self):
        self.f.write("state/principles/files.md", PRINCIPLE + "\nMore.\n")
        self.assertIn("pin-drift", self.f.codes())

    def test_check_rejects_a_design_without_scope(self):
        design = DESIGN % (self.f.sha, self.f.pin)
        self.f.write("state/designs/svc.md", design.replace('scope = ["code:**"]\n', ""))
        nodes, parsed = flow.load(self.f.state)
        codes = [item.code for item in parsed + flow.structural(self.f.state, nodes)]
        self.assertIn("design-unscoped", codes)

    def test_verify_fails_when_the_world_moves(self):
        self.f.commit_code("PORT = 9090\n")
        claims = flow.verify(self.f.state, self.f.cfg(), self.f.nodes())
        self.assertEqual([(cid, ok) for _, cid, ok, _ in claims if not ok], [("C1", False)])

    def test_dream_sees_the_code_move_since_verification(self):
        self.f.commit_code("PORT = 9090\n")
        codes = self.f.codes()
        self.assertIn("claim-false", codes)
        self.assertIn("scope-drift", codes)

    def test_uncovered_change_is_a_blind_spot(self):
        self.f.write("code/deploy.yml", "port: 8080\n")
        git(self.f.code, "add", "-A")
        git(self.f.code, "commit", "-qm", "deploy")
        codes = self.f.codes()
        self.assertIn("uncovered-change", codes)
        self.assertNotIn("claim-false", codes)

    def test_accepted_decision_must_name_what_it_affects(self):
        self.f.write("state/decisions/use-files.md", (DECISION % self.f.pin).replace(
            'affects = ["design:svc"]\n', ""))
        self.assertIn("decision-unscoped", self.f.codes())

    def test_uncited_accepted_decision_is_unlanded(self):
        self.f.write("state/decisions/use-files.md", (DECISION % self.f.pin).replace(
            'affects = ["design:svc"]', 'affects = ["design:svc"]'))
        nodes = self.f.nodes()
        nodes["design:svc"].data["decisions"] = []
        self.assertIn("decision-unlanded", [i.code for i in self.f.dream(nodes)])

    def test_done_feature_whose_claim_is_missing_is_unlanded(self):
        self.f.mark_done()
        self.assertIn("feature-done-unlanded", self.f.codes())

    def test_landed_done_feature_is_prunable(self):
        design = (DESIGN % (self.f.sha, self.f.pin)).replace(
            "\n+++\n\nThe service.", FAST_CLAIM + "\n+++\n\nThe service.")
        self.f.write("state/designs/svc.md", design)
        self.f.mark_done()
        codes = self.f.codes()
        self.assertIn("feature-prunable", codes)
        self.assertNotIn("feature-done-unlanded", codes)

    def test_stamp_records_the_commit_and_clears_scope_drift(self):
        self.f.commit_code("PORT = 9090\n")
        head = git(self.f.code, "rev-parse", "--short", "HEAD")
        design = (DESIGN % (self.f.sha, self.f.pin)).replace('pattern = "8080"',
                                                             'pattern = "9090"')
        self.f.write("state/designs/svc.md", design)
        nodes = self.f.nodes()
        claims = flow.verify(self.f.state, self.f.cfg(), nodes)
        self.assertTrue(all(ok for _, _, ok, _ in claims))
        self.assertIn("scope-drift", self.f.codes())
        self.assertEqual(flow.stamp(self.f.state, self.f.cfg(), self.f.nodes(), claims),
                         ["design:svc"])
        self.assertNotIn("scope-drift", self.f.codes())
        with open(os.path.join(self.f.state, "designs", "svc.md")) as handle:
            self.assertIn(head, handle.read())

    def test_bad_claim_kind_is_rejected(self):
        design = (DESIGN % (self.f.sha, self.f.pin)).replace(
            'check = { kind = "grep"', 'check = { kind = "vibes"')
        self.f.write("state/designs/svc.md", design)
        self.assertIn("claim-uncheckable", self.f.codes())


if __name__ == "__main__":
    unittest.main()
