"""The acceptance artefacts: the feature template and the scheduled CI gate."""

import os
import unittest

from support import MODULE_DIR

import sdlc_issues

ROOT = os.path.abspath(MODULE_DIR)
TEMPLATE = os.path.join(ROOT, ".github", "ISSUE_TEMPLATE", "feature.md")
WORKFLOW = os.path.join(ROOT, ".github", "workflows", "acceptance.yml")


def read(path):
    with open(path, encoding="utf-8") as handle:
        return handle.read()


class FeatureTemplateTest(unittest.TestCase):
    def setUp(self):
        self.text = read(TEMPLATE)
        self.lines = self.text.splitlines()

    def test_exactly_one_criteria_section_after_plan(self):
        headers = [line for line in self.lines if line.strip() == "## Acceptance criteria"]
        self.assertEqual(headers, ["## Acceptance criteria"])
        plan = self.lines.index("## Plan")
        criteria = self.lines.index("## Acceptance criteria")
        self.assertGreater(criteria, plan)

    def test_the_guidance_comment_stays_above_the_header(self):
        criteria = self.lines.index("## Acceptance criteria")
        commentary = "\n".join(self.lines[:criteria])
        self.assertIn("observable checklist items only", commentary)
        self.assertTrue(any(line.strip().startswith("<!--") for line in self.lines[:criteria]))

    def test_an_issue_from_the_template_reports_acceptance_empty(self):
        self.assertEqual(
            [problem.code for problem in sdlc_issues.acceptance_problems(self.text)],
            ["acceptance-empty"],
        )


class AcceptanceWorkflowTest(unittest.TestCase):
    def setUp(self):
        self.text = read(WORKFLOW)

    def test_runs_on_schedule_and_dispatch_only(self):
        self.assertEqual(self.text.splitlines()[0], "name: acceptance")
        self.assertIn("schedule:", self.text)
        self.assertIn('cron: "0 6 * * *"', self.text)
        self.assertIn("workflow_dispatch:", self.text)
        self.assertNotIn("\n  push:", self.text)
        self.assertNotIn("\n  pull_request:", self.text)

    def test_reads_the_ledger_and_nothing_else(self):
        self.assertIn("contents: read", self.text)
        self.assertIn("issues: read", self.text)
        self.assertIn('SDLC_LEGACY: "1"', self.text)
        self.assertIn("SDLC_REPO: smores56/sdlc", self.text)
        self.assertIn("GH_TOKEN: ${{ github.token }}", self.text)

    def test_runs_the_strict_feature_check(self):
        self.assertIn("python3 sdlc_issues.py check --features", self.text)
        self.assertNotIn("--warn", self.text)

    def test_checkout_does_not_persist_credentials(self):
        self.assertIn("actions/checkout@", self.text)
        self.assertIn("persist-credentials: false", self.text)


if __name__ == "__main__":
    unittest.main()
