"""Ranking metadata and `sdlc rank` against a fixture registry."""

import json
import unittest

import sdlc_issues
from test_sdlc_issues import CRITERIA, DESIGN, GhTest, comment, issue, sub


def rank_block(**overrides):
    values = {
        "impact": 3,
        "risk": 3,
        "effort": "M",
        "theme": "system",
        "timing": "any",
        "unblocks": [],
        "hold": False,
    }
    values.update(overrides)
    lines = ["```yaml ranking"]
    for key in (
        "impact",
        "risk",
        "effort",
        "theme",
        "timing",
        "unblocks",
        "hold",
        "after",
    ):
        if key not in values:
            continue
        value = values[key]
        if isinstance(value, list):
            text = "[%s]" % ", ".join(str(item) for item in value)
        elif isinstance(value, bool):
            text = "true" if value else "false"
        else:
            text = str(value)
        lines.append("%s: %s" % (key, text))
    lines.append("```")
    return "\n".join(lines)


def body_with(**overrides):
    return DESIGN + "\n\n" + rank_block(**overrides)


def active(number, title, ranking=None, **overrides):
    body = overrides.pop("body", None)
    if body is None:
        body = DESIGN if ranking is None else body_with(**ranking)
    labels = overrides.pop(
        "labels", ["type:feature", "repo:sdlc", "status:todo"]
    )
    return issue(number, title, body, labels, **overrides)


def approved(number, title, ranking=None, **overrides):
    body = overrides.pop("body", None)
    if body is None:
        body = DESIGN if ranking is None else body_with(**ranking)
    if sdlc_issues.acceptance_section(body) is None:
        body = body.rstrip("\n") + "\n\n" + CRITERIA
    comments = overrides.pop(
        "comments",
        (comment("sam", "Approved design sha256:%s" % sdlc_issues.design_hash(body)),),
    )
    labels = overrides.pop(
        "labels",
        ["type:feature", "repo:sdlc", "status:todo", "status:approved"],
    )
    return issue(
        number,
        title,
        body,
        labels,
        comments=comments,
        sub_issues=(sub(100 + number, "T1: Build"),),
        **overrides,
    )


class RankTest(GhTest):
    def registry(self, features):
        self.serve_list(features)
        for feature in features:
            self.serve_issue(feature)

    def rank(self, *args):
        out = self.run_cli("rank", *args)
        self.assertEqual(out.returncode, 0, out.stderr)
        return out

    def rows(self, *args):
        return json.loads(self.rank("--json", *args).stdout)

    def numbers(self, *args):
        return [row["number"] for row in self.rows(*args)]

    def test_tooling_theme_sorts_ahead_of_a_higher_score(self):
        self.registry(
            [
                active(1, "Tooling", ranking=dict(theme="tooling", impact=1, risk=1, effort="L", unblocks=[10, 11])),
                active(2, "System", ranking=dict(theme="system", impact=5, risk=5, effort="S")),
            ]
        )
        rows = self.rows()
        self.assertEqual([row["number"] for row in rows], [1, 2])
        self.assertGreater(rows[1]["score"], rows[0]["score"])
        self.assertEqual(rows[0]["reason"], "blocks 2, any")
        self.assertIn("reason=blocks 2, any", self.rank().stdout)
        self.assertEqual(self.numbers("--theme", "tooling"), [1])

    def test_open_after_blocker_removes_a_feature_from_the_ready_set(self):
        blocker = active(1, "Blocker")
        dependent = active(2, "Dependent", ranking=dict(after=[1]))
        self.registry([blocker, dependent])
        self.assertEqual(self.numbers(), [1])

        blocker["state"] = "CLOSED"
        blocker["labels"] = [{"name": "type:feature"}, {"name": "status:done"}]
        self.registry([blocker, dependent])
        self.assertEqual(self.numbers(), [2])

    def test_hold_pins_to_the_bottom_and_reports_its_reason(self):
        self.registry(
            [
                active(1, "Held tooling", ranking=dict(theme="tooling", impact=5, hold=True)),
                active(2, "System", ranking=dict(theme="system", impact=1, risk=1)),
            ]
        )
        rows = self.rows()
        self.assertEqual([row["number"] for row in rows], [2, 1])
        self.assertTrue(rows[1]["hold"])
        self.assertIn("hold", rows[1]["reason"])
        self.assertIn("reason=hold", self.rank().stdout)

    def test_timing_lanes_window_human_any_seasonal(self):
        self.registry(
            [
                active(1, "Window", ranking=dict(timing="window")),
                active(2, "Seasonal", ranking=dict(timing="seasonal")),
                active(3, "Human", ranking=dict(timing="human")),
                active(4, "Any", ranking=dict(timing="any")),
            ]
        )
        rows = self.rows()
        self.assertEqual([row["number"] for row in rows], [1, 3, 4, 2])
        self.assertEqual(rows[0]["reason"], "window")

    def test_effort_weighting_orders_s_then_m_then_l(self):
        self.registry(
            [
                active(1, "Small", ranking=dict(effort="S", impact=5, risk=5)),
                active(2, "Medium", ranking=dict(effort="M", impact=5, risk=5)),
                active(3, "Large", ranking=dict(effort="L", impact=5, risk=5)),
            ]
        )
        rows = self.rows()
        self.assertEqual([row["number"] for row in rows], [1, 2, 3])
        self.assertAlmostEqual(rows[0]["score"], 15.0)
        self.assertAlmostEqual(rows[1]["score"], 15.0 / 1.8)
        self.assertAlmostEqual(rows[2]["score"], 5.0)

    def test_missing_metadata_uses_defaults_and_next_falls_back(self):
        self.registry([active(1, "No metadata")])
        row = self.rows()[0]
        self.assertEqual(
            (row["impact"], row["risk"], row["effort"], row["theme"], row["timing"]),
            (3, 3, "M", "system", "any"),
        )
        self.assertEqual((row["unblocks"], row["after"], row["hold"]), ([], [], False))
        self.assertIsNone(row["source"])

        first = approved(1, "First")
        second = approved(2, "Second")
        self.registry([second, first])
        for feature in (first, second):
            self.serve_issue(issue(100 + feature["number"], "T1: Build", labels=["status:todo"]))
        out = self.run_cli("next", "--repo", "test/repo")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("(feature #2)", out.stdout)

        ranked = approved(1, "First", ranking=dict(theme="tooling"))
        self.serve_issue(ranked)
        self.serve_issue(issue(101, "T1: Build", labels=["status:todo"]))
        self.serve_list([second, ranked])
        out = self.run_cli("next", "--repo", "test/repo")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("(feature #1)", out.stdout)

    def test_body_and_comment_sources(self):
        self.registry(
            [
                active(1, "Body", ranking=dict(impact=4)),
                active(
                    2,
                    "Comment",
                    comments=(comment("sam", "\n\n" + rank_block(impact=5)),),
                ),
                active(
                    3,
                    "Not at start",
                    comments=(comment("sam", "Notes\n\n" + rank_block(impact=5)),),
                ),
            ]
        )
        rows = {row["number"]: row for row in self.rows()}
        self.assertEqual(rows[1]["source"], "body")
        self.assertEqual(rows[1]["impact"], 4)
        self.assertEqual(rows[2]["source"], "comment")
        self.assertEqual(rows[2]["impact"], 5)
        self.assertIsNone(rows[3]["source"])
        self.assertEqual(rows[3]["impact"], 3)


class RankingParserTest(unittest.TestCase):
    def test_list_block_parses_inline_and_dashed_lists(self):
        issue_body = (
            DESIGN
            + "\n\n```yaml ranking\nimpact: 5\nunblocks: [7, 8]\nafter:\n  - 9\n"
            + "hold: true\n```\n"
        )
        feature = issue(1, "Feature", issue_body, ["type:feature"])
        ranking = sdlc_issues.ranking_of(feature)
        self.assertEqual(ranking.unblocks, (7, 8))
        self.assertEqual(ranking.after, (9,))
        self.assertTrue(ranking.hold)

    def test_invalid_values_fall_back_to_defaults(self):
        issue_body = (
            DESIGN
            + "\n\n```yaml ranking\nimpact: 9\nrisk: nope\neffort: XL\n"
            + "theme: other\ntiming: someday\nhold: maybe\n```\n"
        )
        feature = issue(1, "Feature", issue_body, ["type:feature"])
        ranking = sdlc_issues.ranking_of(feature)
        self.assertEqual(
            (ranking.impact, ranking.risk, ranking.effort, ranking.theme, ranking.timing),
            (3, 3, "M", "system", "any"),
        )
        self.assertFalse(ranking.hold)
        self.assertEqual(ranking.source, "body")


if __name__ == "__main__":
    unittest.main()
