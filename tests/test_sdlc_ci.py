"""The acceptance artefact: the feature template."""

import os
import unittest

from support import MODULE_DIR

import sdlc_issues

ROOT = os.path.abspath(MODULE_DIR)
TEMPLATE = os.path.join(ROOT, ".github", "ISSUE_TEMPLATE", "feature.md")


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


if __name__ == "__main__":
    unittest.main()
