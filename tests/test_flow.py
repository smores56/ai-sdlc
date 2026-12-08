"""Tests for the file-registry flow: check, verify, dream, stamp."""

import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

MODULE_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, MODULE_DIR)

import sdlc_check as flow  # noqa: E402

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
justifies = ["design:svc#C1"]
principles = { "principle:files" = "%(pin)s" }
+++

Reason.
"""

DESIGN = """+++
id = "design:svc"
title = "Service"
state = "current"
scope = %(scope)s
verified = { at = "2026-12-01", commits = %(commits)s }
principles = { "principle:files" = "%(pin)s" }

[[claims]]
id = "C1"
text = "The port is 8080"
check = { kind = "grep", pattern = "8080", path = "code:app.py" }
%(extra)s
+++

The service.
verified = { at = "body" }
"""

FEATURE = """+++
id = "feature:fast"
title = "Fast path"
status = "active"
opened = "2026-12-02"
targets = ["design:svc"]
%(lands)s
+++

Delta.
"""

IDEA = """+++
id = "idea:drill"
title = "Automate the drill"
status = "%(status)s"
opened = "2026-12-06"
next = "spike"
%(extra)s
+++

## Question

Can a restore drill run unattended?

## What would kill it

The edge cannot reboot itself without a human.
"""

C2 = """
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
    """A state checkout plus code and api checkouts, one commit each."""

    def __init__(self, scope='["code:**"]', repos=None):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = self.tmp.name
        self.state = os.path.join(self.base, "state")
        self.code = os.path.join(self.base, "code")
        self.api = os.path.join(self.base, "api")
        for repo in (self.code, self.api):
            os.makedirs(repo)
            with open(os.path.join(repo, "app.py"), "w") as handle:
                handle.write("PORT = 8080\n")
            git(repo, "init", "-q")
            git(repo, "add", "-A")
            git(repo, "commit", "-qm", "baseline")
        self.write_state("flow.toml",
                         '[repos]\ncode = "../code"\napi = "../api"\n'
                         '[dream]\nstale_days = 9999\n')
        self.write_state("principles/files.md", PRINCIPLE)
        self.pin = flow.blob(os.path.join(self.state, "principles", "files.md"))
        self.write_state("decisions/use-files.md", DECISION % {"pin": self.pin})
        self.commits = {"code": git(self.code, "rev-parse", "HEAD")}
        self.extra = ""
        self.scope = scope
        self.write_design()
        self.write_state("features/fast/feature.md", FEATURE % {"lands": ""})
        git(self.state, "init", "-q")
        git(self.state, "add", "-A")
        git(self.state, "commit", "-qm", "state")

    def write_state(self, rel, text):
        path = os.path.join(self.state, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(text)

    def write_design(self, extra=None):
        commits = "{ " + ", ".join('"%s" = "%s"' % (k, v)
                                   for k, v in self.commits.items()) + " }"
        self.write_state("designs/svc.md",
                         DESIGN % {"scope": self.scope, "commits": commits,
                                   "pin": self.pin, "extra": self.extra if extra is None
                                   else extra})

    def write_feature(self, status="active", lands=""):
        self.write_state("features/fast/feature.md",
                         (FEATURE % {"lands": lands}).replace(
                             'status = "active"', 'status = "%s"' % status))

    def write_task(self, slug="one", status=None, blocked=None):
        lines = ["+++", 'id = "task:%s"' % slug, 'title = "Task"',
                 'feature = "feature:fast"']
        if status is not None:
            lines.append('status = "%s"' % status)
        if blocked is not None:
            lines.append("blocked_by = %s" % blocked)
        lines.extend(["+++", "", "Task.", ""])
        self.write_state("features/fast/tasks/%s.md" % slug, "\n".join(lines))

    def commit(self, repo, text, message="change"):
        with open(os.path.join(repo, "app.py"), "w") as handle:
            handle.write(text)
        git(repo, "add", "-A")
        git(repo, "commit", "-qm", message)

    def commit_state(self, message="state"):
        """Record the tree as git sees it: prune only deletes committed work."""
        git(self.state, "add", "-A")
        git(self.state, "commit", "-qm", message)

    @property
    def cfg(self):
        return flow.config(self.state)

    def nodes(self):
        return flow.load(self.state)[0]

    def findings(self, nodes=None):
        self.nodes_cache = nodes or self.nodes()
        return flow.dream(self.state, self.cfg, self.nodes_cache)

    def dream(self, nodes=None):
        return self.findings(nodes)[0]

    def codes(self, nodes=None):
        return sorted({item.code for item in self.dream(nodes)})

    def claims(self):
        return flow.verify(self.state, self.cfg, self.nodes())

    def stamp(self, found=None):
        if found is None:
            found = self.dream()
        return flow.stamp(self.state, self.cfg, self.nodes(), self.claims(), found)

    def close(self):
        self.tmp.cleanup()


class FlowTest(unittest.TestCase):
    def setUp(self):
        self.f = Fixture()
        self.addCleanup(self.f.close)

    # structure

    def test_clean_fixture_reports_nothing_and_checks_every_claim(self):
        self.assertEqual(self.f.codes(), [])
        self.assertEqual(len(self.f.claims()), 1)
        self.assertTrue(all(ok is True for _, _, ok, _ in self.f.claims()))

    def test_design_without_scope_is_an_error(self):
        self.f.scope = "[]"
        self.f.write_design()
        self.assertIn("design-unscoped", self.f.codes())

    def test_design_without_claims_is_an_error(self):
        text = DESIGN % {"scope": self.f.scope, "pin": self.f.pin,
                         "commits": "{ " + '"code" = "%s" }' % self.f.commits["code"],
                         "extra": ""}
        head, _, rest = text.partition("[[claims]]")
        body = "+++" + rest.split("+++", 2)[-1]
        self.f.write_state("designs/svc.md", head + body)
        self.assertIn("design-claimless", self.f.codes())

    def test_duplicate_claim_id_is_an_error(self):
        self.f.extra = C2.replace('"C2"', '"C1"')
        self.f.write_design()
        self.assertIn("duplicate-claim", self.f.codes())

    def test_expect_must_be_present_or_absent(self):
        self.f.extra = """
[[claims]]
id = "C3"
text = "odd expectation"
check = { kind = "grep", pattern = "8080", expect = "Present", path = "code:app.py" }
"""
        self.f.write_design()
        self.assertIn("claim-uncheckable", self.f.codes())

    def test_claim_path_must_not_be_empty(self):
        self.f.extra = """
[[claims]]
id = "C3"
text = "no path"
check = { kind = "file", path = "" }
"""
        self.f.write_design()
        self.assertIn("claim-uncheckable", self.f.codes())

    def no_unfinished_feature(self):
        """Park the fixture's feature so nothing is building design:svc."""
        text = (FEATURE % {"lands": ""}).replace('status = "active"', 'status = "review"')
        self.f.write_state("features/fast/feature.md", text)

    def test_a_failing_claim_is_pending_while_a_feature_targets_the_design(self):
        self.f.commits = {}
        self.f.write_design()
        git(self.f.state, "add", "-A")
        git(self.f.state, "commit", "-qm", "unverified")
        self.f.commit(self.f.code, "PORT = 9090\n")
        codes = self.f.codes()
        self.assertIn("claim-pending", codes)
        self.assertNotIn("claim-false", codes)
        self.assertEqual(flow.main(["--root", self.f.state, "dream"]), 0)

    def test_a_failing_claim_is_drift_when_no_feature_is_building_the_design(self):
        self.no_unfinished_feature()
        self.f.commit(self.f.code, "PORT = 9090\n")
        self.assertIn("claim-false", self.f.codes())
        self.assertNotIn("claim-pending", self.f.codes())

    def test_proposed_principles_are_reported_not_loaded(self):
        self.f.write_state("principles/proposed/lighter.md",
                           '+++\nid = "principle:lighter"\ntitle = "Lighter"\n+++\n\nbody\n')
        self.assertIn("principle-proposed", self.f.codes())
        self.assertNotIn("principle:lighter", self.f.nodes())

    def test_an_invalid_proposal_is_an_error(self):
        self.f.write_state("principles/proposed/bad.md", "+++\ntitle = \"t\"\n+++\n\nbody\n")
        self.assertIn("proposal-invalid", self.f.codes())

    def test_a_proposal_replacing_a_missing_file_is_an_error(self):
        self.f.write_state("principles/proposed/bad.md",
                           '+++\nid = "principle:x"\ntitle = "X"\n'
                           'replaces = "principles/gone.md"\n+++\n\nbody\n')
        self.assertIn("proposal-invalid", self.f.codes())

    def test_lands_entries_must_be_lists_of_strings(self):
        self.f.write_feature("active", 'lands = { claims = "design:svc#C1" }')
        self.assertIn("bad-frontmatter", self.f.codes())

    def test_a_well_formed_idea_asserts_nothing_and_reports_nothing(self):
        self.f.write_state("ideas/drill/idea.md", IDEA % {"status": "open", "extra": ""})
        self.assertEqual(self.f.codes(), [])

    def test_an_idea_without_a_losing_condition_is_an_error(self):
        self.f.write_state("ideas/drill/idea.md",
                           (IDEA % {"status": "open", "extra": ""}).replace(
                               "## What would kill it", "## Notes"))
        self.assertIn("idea-unfalsifiable", self.f.codes())

    def test_an_answered_idea_is_prunable(self):
        self.f.write_state("ideas/drill/idea.md", IDEA % {"status": "answered", "extra": ""})
        self.assertIn("idea-prunable", self.f.codes())

    def test_an_idea_can_only_become_something_that_exists(self):
        self.f.write_state("ideas/drill/idea.md", IDEA % {
            "status": "open", "extra": 'becomes = ["design:nope"]'})
        self.assertIn("dangling-ref", self.f.codes())

    def test_an_expired_idea_is_reported(self):
        self.f.write_state("ideas/drill/idea.md", IDEA % {
            "status": "open", "extra": 'expires = "2026-01-01"'})
        self.assertIn("idea-expired", self.f.codes())

    def test_an_untouched_idea_goes_stale(self):
        self.f.write_state("ideas/drill/idea.md", IDEA % {"status": "open", "extra": ""})
        with mock.patch("sdlc_check.design_age_hours", return_value=24 * 20000):
            self.assertIn("idea-stale", self.f.codes())

    def test_broken_regex_is_a_finding_not_a_crash(self):
        self.f.extra = """
[[claims]]
id = "C3"
text = "bad regex"
check = { kind = "grep", pattern = "a(b", path = "code:app.py" }
"""
        self.f.write_design()
        self.assertIn("claim-uncheckable", self.f.codes())

    def test_unknown_scope_repo_is_an_error(self):
        self.f.scope = '["cdoe:**"]'
        self.f.write_design()
        self.assertIn("scope-repo-unknown", self.f.codes())

    def test_pin_drifts_when_the_principle_changes(self):
        self.f.write_state("principles/files.md", PRINCIPLE + "\nMore.\n")
        self.assertIn("pin-drift", self.f.codes())

    # drift

    def test_claim_false_when_the_world_moves(self):
        self.no_unfinished_feature()
        self.f.commit(self.f.code, "PORT = 9090\n")
        self.assertIn("claim-false", self.f.codes())

    def test_scope_drift_after_a_commit(self):
        self.f.commit(self.f.code, "PORT = 8080\n# touch\n")
        self.assertIn("scope-drift", self.f.codes())

    def test_untracked_in_scope_file_is_drift(self):
        with open(os.path.join(self.f.code, "deploy.yml"), "w") as handle:
            handle.write("port: 8080\n")
        self.assertIn("scope-drift", self.f.codes())

    def test_a_moved_file_with_no_claim_is_an_uncovered_change(self):
        os.makedirs(os.path.join(self.f.code, "sub"))
        with open(os.path.join(self.f.code, "sub", "x.py"), "w") as handle:
            handle.write("X = 1\n")
        git(self.f.code, "add", "-A")
        git(self.f.code, "commit", "-qm", "add")
        self.assertIn("uncovered-change", self.f.codes())

    def test_unknown_verified_commit_is_an_error(self):
        self.f.commits = {"code": "deadbeefdeadbeef"}
        self.f.write_design()
        self.assertIn("verified-commit-unknown", self.f.codes())

    def test_second_repo_without_a_commit_is_reported(self):
        import shutil
        shutil.rmtree(os.path.join(self.f.api, ".git"))
        self.f.scope = '["code:**", "api:**"]'
        self.f.write_design()
        self.assertIn("repo-unverified", self.f.codes())
        stamped, why = self.f.stamp()
        self.assertEqual(stamped, [])
        self.assertTrue(any("api" in reason for reason in why), why)

    def test_home_scope_ignores_the_state_tree(self):
        self.f.commits = {"home": git(self.f.state, "rev-parse", "HEAD")}
        self.f.scope = '["**"]'
        self.f.write_design()
        self.f.write_state("principles/other/principle.md",
                           "+++\ntitle = \"Other\"\n+++\n\nbody\n")
        git(self.f.state, "add", "-A")
        git(self.f.state, "commit", "-qm", "state edit")
        self.assertNotIn("scope-drift", self.f.codes())

    # decisions and features

    def test_decision_without_justifies_is_ceremony(self):
        self.f.write_state("decisions/use-files.md", (DECISION % {"pin": self.f.pin}).replace(
            'justifies = ["design:svc#C1"]\n', ""))
        self.assertIn("decision-no-claim", self.f.codes())

    def test_decision_justifying_a_missing_claim_is_dangling(self):
        self.f.write_state("decisions/use-files.md", (DECISION % {"pin": self.f.pin}).replace(
            '"design:svc#C1"', '"design:svc#C9"'))
        self.assertIn("decision-dangling", self.f.codes())

    def test_decision_may_justify_a_whole_design(self):
        self.f.write_state("decisions/use-files.md", (DECISION % {"pin": self.f.pin}).replace(
            '"design:svc#C1"', '"design:svc"'))
        self.assertNotIn("decision-dangling", self.f.codes())
        self.assertNotIn("decision-no-claim", self.f.codes())

    def test_done_feature_with_a_missing_claim_is_unlanded(self):
        self.f.write_feature("done", 'lands = { claims = ["design:svc#C2"] }')
        codes = self.f.codes()
        self.assertIn("feature-done-unlanded", codes)
        self.assertNotIn("feature-prunable", codes)

    def test_empty_lands_never_counts_as_landed(self):
        self.f.write_feature("done", 'lands = { claims = [] }')
        codes = self.f.codes()
        self.assertIn("feature-done-unlanded", codes)
        self.assertNotIn("feature-prunable", codes)

    def test_landed_done_feature_is_prunable(self):
        self.f.extra = C2
        self.f.write_design()
        self.f.write_feature("done", 'lands = { claims = ["design:svc#C2"] }')
        codes = self.f.codes()
        self.assertIn("feature-prunable", codes)
        self.assertNotIn("feature-done-unlanded", codes)

    def test_prunable_requires_the_landed_claim_to_hold(self):
        self.f.extra = """
[[claims]]
id = "C2"
text = "The fast path exists"
check = { kind = "file", path = "code:fast.py" }
"""
        self.f.write_design()
        with open(os.path.join(self.f.code, "fast.py"), "w") as handle:
            handle.write("FAST = 1\n")
        git(self.f.code, "add", "-A")
        git(self.f.code, "commit", "-qm", "fast")
        self.f.commits = {"code": git(self.f.code, "rev-parse", "HEAD")}
        self.f.write_design()
        self.f.write_feature("done", 'lands = { claims = ["design:svc#C2"] }')
        os.remove(os.path.join(self.f.code, "fast.py"))
        git(self.f.code, "add", "-A")
        git(self.f.code, "commit", "-qm", "drop fast")
        codes = self.f.codes()
        self.assertIn("feature-done-unlanded", codes)
        self.assertIn("claim-false", codes)
        self.assertNotIn("feature-prunable", codes)

    def test_prune_deletes_exactly_a_landed_done_feature(self):
        self.f.extra = C2
        self.f.write_design()
        self.f.write_feature("done", 'lands = { claims = ["design:svc#C2"] }')
        self.f.write_state("features/keep/feature.md",
                           '+++\ntitle = "Keep"\ntargets = ["design:svc"]\n+++\n\nKeep.\n')
        self.f.write_state("features/keep/state.json", '{"status": "active"}')
        self.f.commit_state()
        directory = os.path.join(self.f.state, "features", "fast")
        self.assertIn("feature-prunable", self.f.codes())
        self.assertEqual(flow.main(["--root", self.f.state, "prune", "fast"]), 0)
        self.assertFalse(os.path.exists(directory))
        self.assertTrue(os.path.exists(
            os.path.join(self.f.state, "features", "keep", "feature.md")))
        self.assertEqual(flow.main(["--root", self.f.state, "check"]), 0)

    def test_prune_deletes_a_committed_abandoned_feature(self):
        self.f.write_feature("abandoned")
        self.f.commit_state()
        self.assertIn("feature-prunable", self.f.codes())
        self.assertEqual(flow.main(["--root", self.f.state, "prune", "fast"]), 0)
        self.assertFalse(os.path.exists(os.path.join(self.f.state, "features", "fast")))
        self.assertEqual(flow.main(["--root", self.f.state, "check"]), 0)

    def test_prune_refuses_a_feature_that_is_not_done(self):
        directory = os.path.join(self.f.state, "features", "fast")
        self.f.write_feature("active")
        self.assertEqual(flow.main(["--root", self.f.state, "prune", "feature:fast"]), 1)
        self.assertTrue(os.path.exists(directory))

    def test_prune_refuses_a_done_feature_that_is_not_landed(self):
        directory = os.path.join(self.f.state, "features", "fast")
        self.f.write_feature("done", 'lands = { claims = ["design:svc#C2"] }')
        self.f.commit_state()
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            self.assertEqual(flow.main(["--root", self.f.state, "prune", "fast"]), 1)
        self.assertIn("is not prunable", stderr.getvalue())
        self.assertTrue(os.path.exists(directory))

    def test_prune_refuses_an_unknown_feature(self):
        self.assertEqual(flow.main(["--root", self.f.state, "prune", "nope"]), 1)

    def test_prune_refuses_a_dirty_feature_directory(self):
        self.f.extra = C2
        self.f.write_design()
        self.f.write_feature("done", 'lands = { claims = ["design:svc#C2"] }')
        directory = os.path.join(self.f.state, "features", "fast")
        note = os.path.join(directory, "notes.md")
        with open(note, "w") as handle:
            handle.write("unsaved\n")
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            self.assertEqual(flow.main(["--root", self.f.state, "prune", "fast"]), 1)
        self.assertIn("notes.md", stderr.getvalue())
        self.assertTrue(os.path.exists(note))

    def test_prune_refuses_a_tree_that_is_not_a_git_checkout(self):
        directory = os.path.join(self.f.state, "features", "fast")
        self.f.write_feature("abandoned")
        shutil.rmtree(os.path.join(self.f.state, ".git"))
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            self.assertEqual(flow.main(["--root", self.f.state, "prune", "fast"]), 1)
        self.assertIn("not a git checkout", stderr.getvalue())
        self.assertTrue(os.path.exists(directory))

    def test_prune_refuses_a_directory_outside_features(self):
        stray = os.path.join(self.f.base, "stray")
        os.makedirs(stray)
        node = flow.Node("feature:stray", "feature", os.path.join(stray, "feature.md"),
                         {"status": "abandoned"}, "", False)
        with self.assertRaises(flow.CheckError) as caught:
            flow.prune(self.f.state, self.f.cfg, self.f.nodes(), node)
        self.assertIn("features/stray", str(caught.exception))
        self.assertTrue(os.path.exists(stray))

    def test_prune_refuses_a_directory_named_other_than_the_slug(self):
        self.f.write_state("features/keep/feature.md",
                           '+++\ntitle = "Keep"\ntargets = ["design:svc"]\n+++\n\nKeep.\n')
        node = flow.Node("feature:other", "feature",
                         os.path.join(self.f.state, "features", "keep", "feature.md"),
                         {"status": "abandoned"}, "", False)
        with self.assertRaises(flow.CheckError) as caught:
            flow.prune(self.f.state, self.f.cfg, self.f.nodes(), node)
        self.assertIn("features/other", str(caught.exception))
        self.assertTrue(os.path.exists(
            os.path.join(self.f.state, "features", "keep", "feature.md")))

    def test_prune_refuses_a_feature_directory_that_is_a_symlink(self):
        self.f.write_state("features/keep/feature.md",
                           '+++\ntitle = "Keep"\ntargets = ["design:svc"]\n+++\n\nKeep.\n')
        self.f.write_state("features/keep/state.json", '{"status": "abandoned"}')
        fast = os.path.join(self.f.state, "features", "fast")
        shutil.rmtree(fast)
        os.symlink(os.path.join(self.f.state, "features", "keep"), fast)
        self.f.commit_state()
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            self.assertEqual(flow.main(["--root", self.f.state, "prune", "fast"]), 1)
        self.assertIn("symlink", stderr.getvalue())
        self.assertTrue(os.path.exists(
            os.path.join(self.f.state, "features", "keep", "feature.md")))

    def test_prune_refuses_an_inbound_reference_that_would_dangle(self):
        self.f.extra = C2
        self.f.write_design()
        self.f.write_feature("done", 'lands = { claims = ["design:svc#C2"] }')
        self.f.write_state("ideas/drill/idea.md",
                           IDEA % {"status": "open", "extra": 'becomes = ["feature:fast"]'})
        self.f.commit_state()
        self.assertNotIn("dangling-ref", self.f.codes())
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            self.assertEqual(flow.main(["--root", self.f.state, "prune", "fast"]), 1)
        self.assertIn("dangling-ref", stderr.getvalue())
        self.assertTrue(os.path.exists(os.path.join(self.f.state, "features", "fast")))

    def test_prune_reports_a_vanished_directory_instead_of_raising(self):
        self.f.write_feature("abandoned")
        self.f.commit_state()
        stderr = io.StringIO()
        with mock.patch("shutil.rmtree", side_effect=OSError("gone")):
            with contextlib.redirect_stderr(stderr):
                self.assertEqual(flow.main(["--root", self.f.state, "prune", "fast"]), 1)
        self.assertIn("cannot prune", stderr.getvalue())

    def test_data_only_feature_lands_files(self):
        self.f.write_state("features/fast/feature.md", """+++
id = "feature:fast"
title = "Fast path"
status = "done"
opened = "2026-12-02"
targets = []
lands = { files = ["notes/imported.md"] }
+++

Delta.
""")
        self.f.write_state("notes/imported.md", "imported\n")
        codes = self.f.codes()
        self.assertIn("feature-prunable", codes)
        self.assertNotIn("feature-no-target", codes)
        self.assertNotIn("feature-done-unlanded", codes)

    def test_data_only_feature_with_a_missing_file_is_unlanded(self):
        self.f.write_state("features/fast/feature.md", """+++
id = "feature:fast"
title = "Fast path"
status = "done"
opened = "2026-12-02"
targets = []
lands = { files = ["notes/imported.md"] }
+++

Delta.
""")
        codes = self.f.codes()
        self.assertIn("feature-done-unlanded", codes)
        self.assertNotIn("feature-prunable", codes)

    # tasks

    def test_unknown_task_status_is_an_error(self):
        self.f.write_task(status="blocked")
        path = os.path.join(self.f.state, "features/fast/tasks/one.md")
        found = self.f.dream()
        self.assertEqual([item.path for item in found if item.code == "bad-status"],
                         [path])

    def test_blocked_by_must_be_a_list(self):
        self.f.write_task(status="todo", blocked='"task:two"')
        path = os.path.join(self.f.state, "features/fast/tasks/one.md")
        found = self.f.dream()
        self.assertEqual([item.path for item in found
                          if item.code == "bad-frontmatter"], [path])

    def test_blocked_by_entries_must_be_strings(self):
        self.f.write_task(status="todo", blocked='["task:two", 7]')
        path = os.path.join(self.f.state, "features/fast/tasks/one.md")
        found = self.f.dream()
        self.assertEqual([item.path for item in found
                          if item.code == "bad-frontmatter"], [path])

    def test_blocked_by_must_name_an_existing_task(self):
        self.f.write_task(status="todo", blocked='["task:ghost"]')
        path = os.path.join(self.f.state, "features/fast/tasks/one.md")
        found = self.f.dream()
        self.assertEqual([item.path for item in found
                          if item.code == "dangling-ref"], [path])

    def test_task_blocker_cycle_is_reported_once(self):
        self.f.write_task("a", status="todo", blocked='["task:b"]')
        self.f.write_task("b", status="todo", blocked='["task:a"]')
        found = self.f.dream()
        cycles = [item for item in found if item.code == "blocker-cycle"]
        self.assertEqual(len(cycles), 1)
        self.assertIn("task:a -> task:b -> task:a", cycles[0].message)
        self.assertEqual(cycles[0].path,
                         os.path.join(self.f.state, "features/fast/tasks/a.md"))

    def test_task_blocking_itself_is_a_cycle(self):
        self.f.write_task("a", status="todo", blocked='["task:a"]')
        found = self.f.dream()
        cycles = [item for item in found if item.code == "blocker-cycle"]
        self.assertEqual(len(cycles), 1)
        self.assertIn("task:a -> task:a", cycles[0].message)
        self.assertEqual(cycles[0].path,
                         os.path.join(self.f.state, "features/fast/tasks/a.md"))

    def test_task_belongs_to_the_feature_that_owns_its_path(self):
        self.f.write_state("features/fast/tasks/one.md",
                           '+++\nid = "task:one"\ntitle = "Task"\n'
                           'status = "todo"\n+++\n\nTask.\n')
        self.assertEqual([item for item in self.f.dream()
                          if item.code in ("missing-ref", "dangling-ref")], [])

    def test_task_with_a_resolvable_blocker_reports_nothing(self):
        self.f.write_task("one", status="todo", blocked='["task:two"]')
        self.f.write_task("two", status="done")
        self.assertEqual(self.f.codes(), [])

    def test_approval_at_must_be_a_string(self):
        self.f.write_feature("active", "approval = { at = 7 }")
        path = os.path.join(self.f.state, "features/fast/feature.md")
        found = self.f.dream()
        self.assertEqual([item.path for item in found
                          if item.code == "bad-frontmatter"], [path])

    def test_approval_must_be_a_table(self):
        self.f.write_feature("active", 'approval = "2026-12-07T12:00:00+00:00"')
        path = os.path.join(self.f.state, "features/fast/feature.md")
        found = self.f.dream()
        self.assertEqual([item.path for item in found
                          if item.code == "bad-frontmatter"], [path])

    def test_approval_at_must_parse_as_a_timestamp(self):
        self.f.write_feature("active", 'approval = { at = "not a date" }')
        path = os.path.join(self.f.state, "features/fast/feature.md")
        found = self.f.dream()
        self.assertEqual([item.path for item in found
                          if item.code == "bad-frontmatter"], [path])

    def test_well_formed_approval_reports_nothing(self):
        self.f.write_feature("active",
                             'approval = { at = "2026-12-07T12:00:00+00:00", '
                             'sha = "%s" }' % ("a" * 64))
        self.assertEqual(self.f.codes(), [])

    def test_a_legacy_approval_only_warns_and_approves_nothing(self):
        self.f.write_feature("active",
                             'approval = { at = "2026-12-07T12:00:00+00:00" }')
        found = self.f.dream()
        self.assertEqual([item.code for item in found if item.code == "approval-legacy"],
                         ["approval-legacy"])
        self.assertFalse(flow.valid_approval(
            {"at": "2026-12-07T12:00:00+00:00"}))

    # stamping

    def test_stamp_records_the_commit_and_clears_scope_drift(self):
        self.f.commit(self.f.code, "PORT = 9090\n")
        head = git(self.f.code, "rev-parse", "HEAD")
        commits = "{ " + ", ".join('"%s" = "%s"' % (k, v)
                                   for k, v in self.f.commits.items()) + " }"
        self.f.write_state("designs/svc.md",
                           (DESIGN % {"scope": self.f.scope, "pin": self.f.pin,
                                      "commits": commits, "extra": ""}).replace(
                               'pattern = "8080"', 'pattern = "9090"'))
        self.assertIn("scope-drift", self.f.codes())
        stamped, why = self.f.stamp()
        self.assertEqual((stamped, why), (["design:svc"], []))
        self.assertNotIn("scope-drift", self.f.codes())
        state, findings = flow.read_state(os.path.join(self.f.state, "designs", "svc.md"))
        self.assertEqual(findings, [])
        self.assertEqual(state["verified"]["commits"]["code"], head)

    def test_stamp_writes_verified_to_state_and_leaves_the_node_alone(self):
        path = os.path.join(self.f.state, "designs", "svc.md")
        with open(path) as handle:
            text = handle.read()
        text = text.replace('verified = { at = "2026-12-01", commits = %s }\n'
                            % ("{ " + '"code" = "%s" }' % self.f.commits["code"]), "")
        self.f.write_state("designs/svc.md", text)
        before = text
        stamped, why = self.f.stamp()
        self.assertEqual(stamped, ["design:svc"], why)
        with open(path) as handle:
            self.assertEqual(handle.read(), before)
        state, _ = flow.read_state(path)
        self.assertIn("at", state["verified"])
        self.assertEqual(state["verified"]["commits"], self.f.commits)

    def test_stamp_refuses_when_a_structural_error_exists(self):
        self.f.scope = '["cdoe:**"]'
        self.f.write_design()
        stamped, why = self.f.stamp()
        self.assertEqual(stamped, [])
        self.assertTrue(any("refused" in reason for reason in why))

    def test_verify_exit_is_nonzero_when_the_frontmatter_is_broken(self):
        self.f.write_state("designs/broken.md", "no fence here\n")
        self.assertEqual(flow.main(["--root", self.f.state, "verify"]), 1)

    def run_flow(self, cwd, argv):
        old = os.getcwd()
        os.chdir(cwd)
        out, err = io.StringIO(), io.StringIO()
        try:
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = flow.main(argv)
        finally:
            os.chdir(old)
        return code, out.getvalue(), err.getvalue()

    def test_tool_checkout_resolves_the_state_tree_named_in_flow_toml(self):
        with tempfile.TemporaryDirectory() as base:
            tool = os.path.join(base, "ai-sdlc")
            state = os.path.join(base, "ai-sdlc-state")
            os.makedirs(tool)
            os.makedirs(os.path.join(state, "designs"))
            with open(os.path.join(state, "flow.toml"), "w") as handle:
                handle.write('[repos]\ntool = "../ai-sdlc"\n')
            with open(os.path.join(state, "designs", "svc.md"), "w") as handle:
                handle.write('+++\nid = "design:svc"\ntitle = "Service"\n+++\n\nBody.\n')
            code, out, err = self.run_flow(tool, ["status"])
        self.assertEqual(code, 0, err)
        self.assertIn("design:svc", out)

    def test_worktree_check_resolves_repos_from_the_main_checkout(self):
        with tempfile.TemporaryDirectory() as base:
            tool = os.path.join(base, "ai-sdlc")
            estate = os.path.join(base, "homelab-platform")
            state = os.path.join(base, "state")
            for path in (tool, estate, state):
                os.makedirs(path)
            with open(os.path.join(tool, "flow.py"), "w") as handle:
                handle.write("# tool\n")
            with open(os.path.join(estate, "app.py"), "w") as handle:
                handle.write("PORT = 8080\n")
            with open(os.path.join(state, "flow.toml"), "w") as handle:
                handle.write('[repos]\ntool = "../ai-sdlc"\n'
                             'estate = "../homelab-platform"\n')
            os.makedirs(os.path.join(state, "designs"))
            with open(os.path.join(state, "designs", "svc.md"), "w") as handle:
                handle.write("\n".join([
                    "+++", 'id = "design:svc"', 'title = "Service"',
                    'state = "current"', 'scope = ["estate:**"]',
                    "", "[[claims]]", 'id = "C1"', 'text = "port"',
                    'check = { kind = "grep", pattern = "8080", path = "estate:app.py" }',
                    "+++", "", "Body.", ""]))
            git(state, "init", "-q")
            git(state, "add", "-A")
            git(state, "commit", "-qm", "state")
            worktree = os.path.join(state, ".worktrees", "slug")
            git(state, "worktree", "add", "-q", "-b", "slug", worktree)
            cfg = flow.config(worktree)
            self.assertEqual(flow.resolve(worktree, cfg, "tool:flow.py")[1], tool)
            self.assertEqual(flow.expand(worktree, cfg, "estate:app.py"),
                             [os.path.join(estate, "app.py")])
            code, out, err = self.run_flow(worktree, ["check"])
            self.assertEqual(code, 0, out + err)
            code, out, err = self.run_flow(worktree, ["verify"])
            self.assertEqual(code, 0, out + err)

    def test_tool_flow_toml_may_name_the_state_tree(self):
        with tempfile.TemporaryDirectory() as base:
            tool = os.path.join(base, "ai-sdlc")
            state = os.path.join(base, "ai-sdlc-state")
            os.makedirs(tool)
            os.makedirs(os.path.join(state, "designs"))
            with open(os.path.join(tool, "flow.toml"), "w") as handle:
                handle.write('state = "../ai-sdlc-state"\n')
            with open(os.path.join(state, "flow.toml"), "w") as handle:
                handle.write("[repos]\n")
            with open(os.path.join(state, "designs", "svc.md"), "w") as handle:
                handle.write('+++\nid = "design:svc"\ntitle = "Service"\n+++\n\nBody.\n')
            code, out, err = self.run_flow(tool, ["status"])
        self.assertEqual(code, 0, err)
        self.assertIn("design:svc", out)

    def test_no_state_tree_exits_nonzero_and_names_what_it_looked_for(self):
        with tempfile.TemporaryDirectory() as bare:
            code, out, err = self.run_flow(bare, ["status"])
        self.assertNotEqual(code, 0)
        self.assertIn("no state tree", err)
        self.assertIn(bare, err)
        self.assertIn("flow.toml", err)

    def test_empty_state_tree_exits_zero_and_says_so(self):
        with tempfile.TemporaryDirectory() as empty:
            os.makedirs(os.path.join(empty, "designs"))
            with open(os.path.join(empty, "flow.toml"), "w") as handle:
                handle.write("[repos]\n")
            code, out, err = self.run_flow(empty, ["status"])
        self.assertEqual(code, 0, err)
        self.assertIn("no designs", out)

    def test_directory_with_no_state_tree_exits_nonzero(self):
        empty = tempfile.TemporaryDirectory()
        self.addCleanup(empty.cleanup)
        self.assertEqual(flow.main(["--root", empty.name, "check"]), 3)


class StateFileTest(unittest.TestCase):
    AT = "2026-12-07T12:00:00+00:00"
    SHA = "a" * 64

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = self.tmp.name
        self.path = os.path.join(self.root, "features", "fast", "feature.md")
        os.makedirs(os.path.dirname(self.path))
        self.write(os.path.join(self.root, "flow.toml"), "[repos]\n")
        self.write(self.path,
                   '+++\n'
                   'id = "feature:fast"\n'
                   'title = "Fast path"\n'
                   'status = "active"\n'
                   'targets = ["design:svc"]\n'
                   '+++\n\n'
                   'Delta.\n')

    def write(self, path, text):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(text)

    def read(self, path):
        with open(path, encoding="utf-8") as handle:
            return handle.read()

    def test_json_round_trip_preserves_every_key(self):
        flow.write_state(self.path, {"status": "active"})
        data, findings = flow.read_state(self.path)
        self.assertEqual((data, findings), ({"status": "active"}, []))
        flow.write_state(self.path, {"approval": {"at": self.AT, "sha": self.SHA}})
        data, _ = flow.read_state(self.path)
        self.assertEqual(data, {"status": "active",
                                "approval": {"at": self.AT, "sha": self.SHA}})
        with open(flow.state_file(self.path), encoding="utf-8") as handle:
            self.assertEqual(json.load(handle), data)

    def test_state_merges_over_frontmatter_without_touching_the_node(self):
        before = self.read(self.path)
        flow.write_state(self.path, {"status": "done", "priority": 2})
        nodes, findings = flow.load(self.root)
        self.assertEqual(findings, [])
        self.assertEqual(nodes["feature:fast"].data["status"], "done")
        self.assertEqual(nodes["feature:fast"].data["priority"], 2)
        self.assertEqual(nodes["feature:fast"].data["title"], "Fast path")
        self.assertEqual(self.read(self.path), before)

    def test_invalid_state_json_is_a_finding_not_a_crash(self):
        self.write(os.path.join(self.root, "features", "fast", "state.json"), "{not json")
        nodes, findings = flow.load(self.root)
        self.assertIn("feature:fast", nodes)
        self.assertEqual([item.code for item in findings], ["bad-state"])
        self.assertEqual(flow.main(["--root", self.root, "check"]), 1)

    def test_write_refuses_to_clobber_invalid_state(self):
        path = os.path.join(self.root, "features", "fast", "state.json")
        self.write(path, "{not json")
        with self.assertRaises(flow.FrontmatterError):
            flow.write_state(self.path, {"status": "done"})
        self.assertEqual(self.read(path), "{not json")

    def test_approval_sha_covers_feature_and_tasks(self):
        task = os.path.join(self.root, "features", "fast", "tasks", "one.md")
        self.write(task, '+++\nid = "task:one"\ntitle = "One"\n+++\n\nTask.\n')
        first = flow.approval_sha(self.path)
        self.assertEqual(flow.approval_sha(self.path), first)
        self.write(task, '+++\nid = "task:one"\ntitle = "One"\n+++\n\nTask changed.\n')
        self.assertNotEqual(flow.approval_sha(self.path), first)
        self.write(task, '+++\nid = "task:one"\ntitle = "One"\n+++\n\nTask.\n')
        flow.write_state(self.path, {"approval": {"at": self.AT, "sha": first}})
        self.assertEqual(flow.approval_sha(self.path), first)

    def test_valid_approval_requires_at_and_a_sha(self):
        self.assertTrue(flow.valid_approval({"at": self.AT, "sha": self.SHA}))
        self.assertFalse(flow.valid_approval({"at": self.AT}))
        self.assertFalse(flow.valid_approval({"at": self.AT, "sha": "abc"}))
        self.assertFalse(flow.valid_approval({"at": "not a date", "sha": self.SHA}))
        self.assertFalse(flow.valid_approval(
            {"at": self.AT, "sha": self.SHA, "extra": 1}))

    def test_no_state_writer_uses_startswith(self):
        source = self.read(os.path.join(MODULE_DIR, "sdlc_check.py"))
        for name in ("set_verified", "set_approval", "set_task_status"):
            self.assertNotIn(name, source)
        writer = source[source.index("def write_state"):source.index("def parse_lines")]
        self.assertNotIn("startswith", writer)


class PathTests(unittest.TestCase):
    def test_repo_root_keeps_the_callers_path_namespace(self):
        with tempfile.TemporaryDirectory() as base:
            real = os.path.join(base, "real")
            estate = os.path.join(base, "estate")
            os.makedirs(real)
            os.makedirs(estate)
            with open(os.path.join(estate, "app.py"), "w") as handle:
                handle.write("PORT = 8080\n")
            with open(os.path.join(real, "flow.toml"), "w") as handle:
                handle.write('[repos]\nestate = "../estate"\n')
            os.makedirs(os.path.join(real, "designs", "svc"))
            with open(os.path.join(real, "designs", "svc", "design.md"), "w") as handle:
                handle.write('+++\ntitle = "Service"\n+++\n\nBody.\n')
            git(real, "init", "-q")
            git(real, "add", "-A")
            git(real, "commit", "-qm", "baseline")
            link = os.path.join(base, "link")
            os.symlink(real, link)
            git(real, "worktree", "add", "-q", "-b", "slug",
                os.path.join(real, ".worktrees", "slug"))
            via = os.path.join(link, ".worktrees", "slug")
            # git answers with the real path; a symlinked prefix (/private on
            # macOS) must not leak into the caller's repo paths.
            self.assertEqual(flow.repo_root(via), os.path.normpath(link))
            cfg = flow.config(via)
            self.assertEqual(flow.expand(via, cfg, "estate:app.py"),
                             [os.path.join(estate, "app.py")])
            self.assertTrue(flow.state_path(
                link, os.path.join(real, "designs", "svc", "design.md")))


if __name__ == "__main__":
    unittest.main()
