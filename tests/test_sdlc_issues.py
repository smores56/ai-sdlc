"""CLI tests against a fake `gh` on PATH that records every call and serves canned JSON."""

import importlib
import io
import json
import os
import subprocess
import sys
import tempfile
import tomllib
import unittest
from unittest import mock

from support import COMMENT_AT, CRITERIA, DESIGN, DESIGN_SHA, MODULE_DIR, run_cli, write_script

import sdlc_issues

import sdlc_check as flow

FAKE_GH = '''#!{python}
import json, os, sys

state = os.environ["FAKE_GH_STATE"]
args = sys.argv[1:]
with open(os.path.join(state, "calls.jsonl"), "a") as fh:
    fh.write(json.dumps(args) + "\\n")

def read(name):
    path = os.path.join(state, name)
    if not os.path.exists(path):
        sys.stderr.write("fake gh: no canned response for %s\\n" % name)
        sys.exit(3)
    with open(path) as fh:
        return fh.read()

if args[:2] == ["issue", "list"]:
    sys.stdout.write(read("list.json"))
elif args[:2] == ["issue", "view"]:
    sys.stdout.write(read("issue-%s.json" % args[2]))
elif args[:2] == ["issue", "create"]:
    sys.stdout.write(read("create_url.txt"))
elif args[:2] == ["issue", "edit"]:
    # Dependency and title edits rewrite the canned issue, so a later read
    # sees what GitHub would hold.
    path = os.path.join(state, "issue-%s.json" % args[2])
    if os.path.exists(path):
        with open(path) as fh:
            iss = json.load(fh)
        for index, arg in enumerate(args):
            if arg == "--title":
                iss["title"] = args[index + 1]
        blocked = list((iss.get("blockedBy") or {}).get("nodes") or [])
        for index, arg in enumerate(args):
            if arg == "--add-blocked-by":
                for number in str(args[index + 1]).split(","):
                    if not any(node["number"] == int(number) for node in blocked):
                        blocked.append({"number": int(number), "title": "", "state": "OPEN"})
            elif arg == "--remove-blocked-by":
                for number in str(args[index + 1]).split(","):
                    blocked = [node for node in blocked if node["number"] != int(number)]
        iss["blockedBy"] = {"nodes": blocked, "totalCount": len(blocked)}
        labels = list(iss.get("labels") or [])
        for index, arg in enumerate(args):
            if arg == "--add-label":
                for name in str(args[index + 1]).split(","):
                    if not any(item.get("name") == name for item in labels):
                        labels.append({"name": name})
            elif arg == "--remove-label":
                for name in str(args[index + 1]).split(","):
                    labels = [item for item in labels if item.get("name") != name]
        iss["labels"] = labels
        with open(path, "w") as fh:
            json.dump(iss, fh)
    sys.stdout.write("")
elif args[:2] == ["issue", "close"]:
    path = os.path.join(state, "issue-%s.json" % args[2])
    if os.path.exists(path):
        with open(path) as fh:
            iss = json.load(fh)
        iss["state"] = "CLOSED"
        with open(path, "w") as fh:
            json.dump(iss, fh)
    sys.stdout.write("")
elif args[:2] == ["issue", "comment"]:
    if "--body-file" in args:
        with open(os.path.join(state, "last-comment.md"), "w") as fh:
            fh.write(sys.stdin.read())
    elif "--body" in args:
        with open(os.path.join(state, "last-comment.md"), "w") as fh:
            fh.write(args[args.index("--body") + 1])
    sys.stdout.write("")
elif args[:2] == ["api", "graphql"]:
    number = None
    for arg in args:
        if arg.startswith("number="):
            number = int(arg.split("=", 1)[1])
    def task_node(node):
        path = os.path.join(state, "issue-%d.json" % node["number"])
        if os.path.exists(path):
            with open(path) as fh:
                return json.load(fh)
        return node
    def feature_node(feature):
        subs = []
        for node in (feature.get("subIssues") or {}).get("nodes", []):
            task = task_node(node)
            subs.append({
                "number": task.get("number", node["number"]),
                "title": task.get("title") or node.get("title"),
                "state": task.get("state") or node.get("state"),
                "url": task.get("url"),
                "labels": {"nodes": task.get("labels", [])},
                "blockedBy": task.get("blockedBy", {"nodes": []}),
            })
        return {
            "number": feature["number"],
            "title": feature["title"],
            "body": feature.get("body", ""),
            "state": feature["state"],
            "url": feature.get("url"),
            "labels": {"nodes": feature.get("labels", [])},
            "comments": {"nodes": feature.get("comments", [])},
            "subIssues": {"nodes": subs},
        }
    if number is None:
        features = [
            feature for feature in json.loads(read("list.json"))
            if "type:feature" in [label.get("name") for label in feature.get("labels", [])]
        ]
        payload = {"data": {"repository": {"issues": {
            "nodes": [feature_node(feature) for feature in features]}}}}
    else:
        feature = json.loads(read("issue-%d.json" % number))
        payload = {"data": {"repository": {"issue": feature_node(feature)}}}
    sys.stdout.write(json.dumps(payload))
else:
    sys.stderr.write("fake gh: unexpected args %r\\n" % (args,))
    sys.exit(2)
'''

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
exit_path = os.path.join(state, "revdiff-exit.txt")
if os.path.exists(exit_path):
    with open(exit_path) as fh:
        sys.exit(int(fh.read().strip()))
'''

FAKE_FZF = '''#!{python}
import json, os, sys

state = os.environ["FAKE_GH_STATE"]
args = sys.argv[1:]
rows = sys.stdin.read().splitlines()
sys.stderr.write("fzf draws its ui here\\n")
with open(os.path.join(state, "fzf.jsonl"), "a") as fh:
    fh.write(json.dumps(args) + "\\n")
with open(os.path.join(state, "rows.txt"), "w") as fh:
    fh.write("\\n".join(rows))
sys.exit(0)
'''

EXPORT = (
    "## issue-1.md:7 ( )\n"
    "Make this a link.\n"
    "\n"
    "## issue-1.md:13-15 ( )\n"
    "Split the plan.\n"
)

FILE_EXPORT = (
    "## issue-1.md (file-level)\n"
    "Body is long.\n"
    "\n"
    "## issue-1.md:13 ( )\n"
    " first\n"
    "second\n"
)


def label(name):
    return {"name": name}


def comment(author, body, at=COMMENT_AT):
    return {"author": {"login": author}, "body": body, "createdAt": at}


def nodes(items):
    return {"nodes": list(items), "totalCount": len(items)}


def sub(number, title, state="OPEN"):
    return {"number": number, "title": title, "state": state}


def issue(
    number,
    title,
    body="",
    labels=(),
    comments=(),
    state="OPEN",
    sub_issues=(),
    parent=None,
    blocked_by=(),
    url=None,
):
    return {
        "number": number,
        "title": title,
        "body": body,
        "state": state,
        "labels": [label(name) for name in labels],
        "comments": list(comments),
        "parent": nodes(parent or []),
        "subIssues": nodes(sub_issues),
        "blockedBy": nodes(blocked_by),
        "url": url or "https://github.com/test/repo/issues/%d" % number,
    }


def todo_feature(**overrides):
    fields = dict(
        number=1,
        title="Reduce bespoke tooling",
        body=DESIGN + CRITERIA,
        labels=["type:feature", "repo:nix-config", "status:todo"],
    )
    fields.update(overrides)
    return issue(**fields)


def approved_feature(**overrides):
    fields = dict(
        number=1,
        title="Reduce bespoke tooling",
        body=DESIGN + CRITERIA,
        labels=("type:feature", "repo:nix-config", "status:todo", "status:approved"),
        sub_issues=(sub(10, "T1: Build"), sub(11, "T2: Wire")),
    )
    fields.update(overrides)
    if "comments" not in overrides:
        body = fields["body"]
        fields["comments"] = (
            comment(
                "sam",
                "Approved design sha256:%s\nApproved criteria sha256:%s"
                % (sdlc_issues.design_hash(body), sdlc_issues.criteria_hash(body)),
            ),
        )
    return issue(**fields)


class DesignHashTest(unittest.TestCase):
    def test_pinned_canonical_hash(self):
        self.assertEqual(sdlc_issues.design_hash(DESIGN), DESIGN_SHA)

    def test_ignores_crlf_trailing_space_and_blank_edges(self):
        noisy = DESIGN.replace("\n", "\r\n").replace(
            "1. One issue per feature.", "1. One issue per feature.   "
        )
        noisy = noisy.replace("## Plan", "\n\n## Plan") + "\r\n\r\n"
        self.assertEqual(sdlc_issues.design_hash(noisy), DESIGN_SHA)

    def test_annotation_lines_are_hashed_like_any_other_line(self):
        for indent in ("", "  "):
            with self.subTest(indent=indent):
                annotated = DESIGN.replace(
                    "Use GitHub issues.",
                    "%s> Sam: Is a label enough?\nUse GitHub issues." % indent,
                )
                self.assertNotEqual(sdlc_issues.design_hash(annotated), DESIGN_SHA)

    def test_stops_at_next_h2(self):
        changed_plan = DESIGN.replace("- [ ] T1: Build", "- [ ] T1: Different")
        self.assertEqual(sdlc_issues.design_hash(changed_plan), DESIGN_SHA)

    def test_missing_design_section(self):
        self.assertIsNone(sdlc_issues.design_hash("## Plan\n\n- [ ] T1: Build\n"))


class GhTest(unittest.TestCase):
    """Fake gh on PATH plus a temp registry; SDLC_REPO is test/repo."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = self.tmp.name
        self.state = os.path.join(self.root, "state")
        self.bin = os.path.join(self.root, "bin")
        os.makedirs(self.state)
        os.makedirs(self.bin)
        self.script("gh", FAKE_GH)

    def script(self, name, source):
        return write_script(self.bin, name, source)

    def serve(self, name, payload):
        with open(os.path.join(self.state, name), "w") as fh:
            fh.write(payload if isinstance(payload, str) else json.dumps(payload))

    def serve_list(self, issues):
        self.serve("list.json", issues)

    def serve_issue(self, iss):
        self.serve("issue-%d.json" % iss["number"], iss)

    def serve_feature(self, feature):
        self.serve_list([feature])
        self.serve_issue(feature)

    def serve_tasks(self):
        self.serve_issue(issue(10, "T1: Build", labels=["status:todo"]))
        self.serve_issue(issue(11, "T2: Wire", labels=["status:todo"]))

    def fakes(self):
        self.script("revdiff", FAKE_REVDIFF)
        self.script("fzf", FAKE_FZF)

    def reset_calls(self):
        path = os.path.join(self.state, "calls.jsonl")
        if os.path.exists(path):
            os.unlink(path)

    def recorded(self, name):
        path = os.path.join(self.state, name)
        if not os.path.exists(path):
            return []
        with open(path) as fh:
            return [json.loads(line) for line in fh if line.strip()]

    def calls(self):
        return self.recorded("calls.jsonl")

    def calls_for(self, *prefix):
        return [call for call in self.calls() if call[: len(prefix)] == list(prefix)]

    def fzf_calls(self):
        return self.recorded("fzf.jsonl")

    def run_cli(self, *args, stdin=None, path=None, extra_env=None):
        env = dict(os.environ)
        env["PATH"] = self.bin + os.pathsep + (path if path is not None else env.get("PATH", ""))
        env["SDLC_REPO"] = "test/repo"
        # The machine checkout must not decide what a test reads.
        env.pop("AI_SDLC_STATE", None)
        env["FAKE_GH_STATE"] = self.state
        env.update(extra_env or {})
        return run_cli(args, env, stdin)


class ListTest(GhTest):
    def setUp(self):
        super().setUp()
        self.active = issue(
            1,
            "Reduce bespoke tooling",
            DESIGN,
            ["type:feature", "repo:nix-config", "status:todo"],
        )
        self.done = issue(
            2,
            "Old done thing",
            DESIGN,
            ["type:feature", "repo:tool", "status:done"],
            state="CLOSED",
        )
        self.canceled = issue(
            3,
            "Canceled thing",
            DESIGN,
            ["type:feature", "repo:other", "status:canceled"],
        )
        self.task = issue(4, "Task not a feature", "", ["status:todo"])
        self.serve_list([self.active, self.done, self.canceled, self.task])

    def test_default_excludes_terminal_and_non_features(self):
        out = self.run_cli("list", "--repo", "test/repo")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("#1", out.stdout)
        self.assertIn("Reduce bespoke tooling", out.stdout)
        self.assertIn("nix-config", out.stdout)
        self.assertIn("todo", out.stdout)
        for missing in ("#2", "#3", "#4"):
            self.assertNotIn(missing, out.stdout)

    def test_all_includes_closed_and_terminal(self):
        out = self.run_cli("list", "--all", "--repo", "test/repo")
        self.assertEqual(out.returncode, 0, out.stderr)
        for present in ("#1", "#2", "#3"):
            self.assertIn(present, out.stdout)
        self.assertNotIn("#4", out.stdout)

    def test_path_format_is_tab_separated(self):
        out = self.run_cli("list", "--all", "--format", "path", "--repo", "test/repo")
        self.assertEqual(out.returncode, 0, out.stderr)
        rows = [line.split("\t") for line in out.stdout.strip().splitlines()]
        self.assertEqual(len(rows), 3)
        self.assertEqual(rows[0], ["1", "Reduce bespoke tooling", "todo", "nix-config"])
        self.assertEqual(rows[1][:3], ["2", "Old done thing", "done"])
        self.assertEqual(rows[1][3], "tool")
        self.assertEqual(rows[2][2], "canceled")

    def test_json_format_is_an_array(self):
        out = self.run_cli("list", "--format", "json", "--repo", "test/repo")
        self.assertEqual(out.returncode, 0, out.stderr)
        rows = json.loads(out.stdout)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["number"], 1)
        self.assertEqual(rows[0]["title"], "Reduce bespoke tooling")
        self.assertEqual(rows[0]["status"], "todo")
        self.assertEqual(rows[0]["repo"], "nix-config")

    def test_human_format_appends_approval_suffixes(self):
        cases = (
            ((), "todo"),
            (("status:approved",), "todo+approved"),
            (("status:needs-reapproval",), "todo+needs-reapproval"),
            (("status:approved", "status:needs-reapproval"), "todo+needs-reapproval"),
        )
        for extra, expected in cases:
            with self.subTest(labels=extra):
                labels = ["type:feature", "repo:nix-config", "status:todo", *extra]
                self.serve_list([issue(9, "Feature", DESIGN, labels)])
                out = self.run_cli("list", "--repo", "test/repo")
                self.assertEqual(out.returncode, 0, out.stderr)
                self.assertEqual(out.stdout.strip(), "#9 [%s] nix-config Feature" % expected)

    def test_every_gh_call_names_the_registry_repo(self):
        self.run_cli("list", "--repo", "test/repo")
        for call in self.calls():
            self.assertIn("--repo", call)
            self.assertEqual(call[call.index("--repo") + 1], "test/repo")


class ShowTest(GhTest):
    def setUp(self):
        super().setUp()
        self.serve_feature(todo_feature(comments=[comment("sam", "Please clarify the rollout.")]))

    def test_show_prints_body_and_comment_thread(self):
        out = self.run_cli("show", "1", "--repo", "test/repo")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("Use GitHub issues.", out.stdout)
        self.assertIn("Please clarify the rollout.", out.stdout)
        self.assertIn("sam", out.stdout)

    def test_show_resolves_a_title_substring(self):
        out = self.run_cli("show", "bespoke", "--repo", "test/repo")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("Use GitHub issues.", out.stdout)


class StatusTest(GhTest):
    def status(self, **feature_overrides):
        self.serve_feature(approved_feature(**feature_overrides))
        self.serve_tasks()
        out = self.run_cli("status", "1", "--repo", "test/repo")
        self.assertEqual(out.returncode, 0, out.stderr)
        return out.stdout

    def test_approved_reports_hashes_author_and_counts(self):
        self.serve_feature(approved_feature())
        self.serve_issue(issue(10, "T1: Build", labels=["status:todo"]))
        self.serve_issue(
            issue(
                11,
                "T2: Wire",
                labels=["status:todo"],
                blocked_by=[sub(12, "T1 scaffold")],
            )
        )
        out = self.run_cli("status", "1", "--repo", "test/repo")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("design_sha256=%s" % DESIGN_SHA, out.stdout)
        self.assertIn("approved_sha256=%s" % DESIGN_SHA, out.stdout)
        self.assertIn("approved_by=sam", out.stdout)
        self.assertIn("approved_at=%s" % COMMENT_AT, out.stdout)
        self.assertIn("approval=approved", out.stdout)
        self.assertIn("open=2", out.stdout)
        self.assertIn("ready=1", out.stdout)
        self.assertIn("blocked=1", out.stdout)

    def test_stale_when_design_changed_after_approval(self):
        old = DESIGN.replace("Use GitHub issues.", "Use a different tracker.")
        out = self.status(
            comments=(comment("sam", "Approved design sha256:%s" % sdlc_issues.design_hash(old)),),
        )
        self.assertIn("approval=stale", out)
        self.assertIn("re-approval", out)

    def test_needs_reapproval_label_beats_approval(self):
        out = self.status(
            labels=(
                "type:feature",
                "repo:nix-config",
                "status:todo",
                "status:approved",
                "status:needs-reapproval",
            )
        )
        self.assertIn("approval=stale", out)

    def test_missing_without_approval(self):
        out = self.status(labels=("type:feature", "repo:nix-config", "status:todo"))
        self.assertIn("approval=missing", out)

    def test_status_uses_one_graphql_fetch(self):
        self.status()
        self.assertEqual(len(self.calls_for("api", "graphql")), 1)
        self.assertEqual(self.calls_for("issue", "view"), [])

    def test_approval_lines_that_are_not_the_whole_comment_do_not_count(self):
        for body in (
            "> Approved design sha256:%s" % DESIGN_SHA,
            "### Review\n\nApproved design sha256:%s\n\nLooks fine." % DESIGN_SHA,
        ):
            with self.subTest(body=body):
                out = self.status(
                    labels=("type:feature", "repo:nix-config", "status:todo"),
                    comments=(comment("sam", body),),
                )
                self.assertIn("approval=missing", out)


class NextTest(GhTest):
    def ready_fixture(self, **feature_overrides):
        self.serve_feature(approved_feature(**feature_overrides))
        self.serve_tasks()

    def test_next_uses_one_graphql_fetch(self):
        self.ready_fixture()
        out = self.run_cli("next", "1", "--repo", "test/repo")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(len(self.calls_for("api", "graphql")), 1)
        self.assertEqual(self.calls_for("issue", "view"), [])

    def test_next_prints_the_ready_task(self):
        self.ready_fixture()
        out = self.run_cli("next", "1", "--repo", "test/repo")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("#10", out.stdout)
        self.assertIn("T1: Build", out.stdout)

    def test_next_without_feature_uses_first_active(self):
        self.ready_fixture()
        out = self.run_cli("next", "--repo", "test/repo")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("#10", out.stdout)

    def test_next_refuses_with_the_blocker(self):
        self.ready_fixture()
        self.serve_issue(
            issue(10, "T1: Build", labels=["status:todo"], blocked_by=[sub(7, "T0: Setup")])
        )
        self.serve_issue(issue(11, "T2: Wire", labels=["status:done"], state="CLOSED"))
        out = self.run_cli("next", "1", "--repo", "test/repo")
        self.assertNotEqual(out.returncode, 0)
        self.assertIn("#7", out.stderr)
        self.assertIn("blocked by", out.stderr)

    def test_next_refuses_when_design_is_stale(self):
        old = DESIGN.replace("Use GitHub issues.", "Use a different tracker.")
        self.ready_fixture(
            comments=(comment("sam", "Approved design sha256:%s" % sdlc_issues.design_hash(old)),),
        )
        out = self.run_cli("next", "1", "--repo", "test/repo")
        self.assertNotEqual(out.returncode, 0)
        self.assertIn("re-approval", out.stderr)

    def test_next_refuses_when_approval_is_missing(self):
        self.ready_fixture(labels=("type:feature", "repo:nix-config", "status:todo"))
        out = self.run_cli("next", "1", "--repo", "test/repo")
        self.assertNotEqual(out.returncode, 0)
        self.assertIn("not approved", out.stderr)
        self.assertIn("approve", out.stderr)

    def test_next_allows_an_unsealed_legacy_approval(self):
        self.ready_fixture(
            comments=(comment("sam", "Approved design sha256:%s" % DESIGN_SHA),),
        )
        out = self.run_cli("next", "1", "--repo", "test/repo")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("#10", out.stdout)

    def test_next_refuses_invalid_criteria(self):
        self.ready_fixture(
            body=DESIGN + "## Acceptance criteria\n\n- [ ] Make the UI better.\n",
            comments=(comment("sam", "Approved design sha256:%s" % DESIGN_SHA),),
        )
        out = self.run_cli("next", "1", "--repo", "test/repo")
        self.assertEqual(out.returncode, 1)
        self.assertEqual(
            out.stderr.strip().splitlines(),
            [
                "#1 has invalid acceptance criteria; refusing to start work",
                "  error acceptance-vague #1: item 1 contains vague word 'better': "
                "'Make the UI better.'",
            ],
        )

    def test_next_refuses_missing_criteria(self):
        self.ready_fixture(
            body=DESIGN,
            comments=(comment("sam", "Approved design sha256:%s" % DESIGN_SHA),),
        )
        out = self.run_cli("next", "1", "--repo", "test/repo")
        self.assertEqual(out.returncode, 1)
        self.assertIn(
            "  error acceptance-missing #1: no '## Acceptance criteria' section",
            out.stderr,
        )


class ApproveTest(GhTest):
    def setUp(self):
        super().setUp()
        self.feature = todo_feature()
        self.serve_feature(self.feature)

    def test_requires_a_tty_without_yes(self):
        out = self.run_cli("approve", "1")
        self.assertNotEqual(out.returncode, 0)
        self.assertIn("TTY", out.stderr + out.stdout)
        self.assertEqual(self.calls(), [])

    def test_adds_label_and_posts_hash_comment(self):
        out = self.run_cli("approve", "1", "--yes", "--repo", "test/repo")
        self.assertEqual(out.returncode, 0, out.stderr)
        edits = self.calls_for("issue", "edit")
        self.assertEqual(len(edits), 1)
        edit = edits[0]
        self.assertEqual(edit[edit.index("--add-label") + 1], "status:approved")
        self.assertNotIn("status:todo", edit)
        comments = self.calls_for("issue", "comment")
        self.assertEqual(len(comments), 1)
        self.assertEqual(
            comments[0][comments[0].index("--body") + 1],
            "Approved design sha256:%s\nApproved criteria sha256:%s"
            % (DESIGN_SHA, sdlc_issues.criteria_hash(self.feature["body"])),
        )
        self.assertIn("sha256:%s" % DESIGN_SHA, out.stdout)

    def test_refuses_every_invalid_criteria_shape(self):
        cases = (
            ("", "#1 has no '## Acceptance criteria' section; refusing to approve"),
            ("## Acceptance criteria\n\n",
             "#1 has no acceptance criteria items; refusing to approve"),
            ("## Acceptance criteria\n\n- [ ] `sdlc check` exits 0.\n\n"
             "## Acceptance criteria\n\n- [ ] `sdlc show` exits 0.\n",
             "#1 has more than one '## Acceptance criteria' section; refusing to approve"),
            ("## Acceptance criteria\n\nAll of the above.\n",
             "#1 '## Acceptance criteria' contains a non-checklist line 2: "
             "'All of the above.'; refusing to approve"),
            ("## Acceptance criteria\n\n- [ ] TBD\n",
             "#1 criterion 1 is a placeholder: 'TBD'; refusing to approve"),
            ("## Acceptance criteria\n\n- [ ] Make the UI better.\n",
             "#1 criterion 1 contains vague word 'better': 'Make the UI better.'; "
             "refusing to approve"),
            ("## Acceptance criteria\n\n- [ ] The system is reliable.\n",
             "#1 criterion 1 is not observable (no command, path, symbol, URL, issue, "
             "number, or literal): 'The system is reliable.'; refusing to approve"),
        )
        for section, expected in cases:
            with self.subTest(expected=expected):
                self.reset_calls()
                self.serve_feature(todo_feature(body=DESIGN + section))
                out = self.run_cli("approve", "1", "--yes", "--repo", "test/repo")
                self.assertEqual(out.returncode, 1)
                self.assertEqual(out.stderr.strip(), expected)
                self.assertEqual(self.calls_for("issue", "edit"), [])
                self.assertEqual(self.calls_for("issue", "comment"), [])

    def test_every_finding_prints_before_refusing(self):
        body = DESIGN + (
            "## Acceptance criteria\n\n- [ ] TBD\n- [ ] Make it better.\n"
        )
        self.serve_feature(todo_feature(body=body))
        out = self.run_cli("approve", "1", "--yes", "--repo", "test/repo")
        self.assertEqual(out.returncode, 1)
        self.assertEqual(
            out.stderr.strip().splitlines(),
            [
                "#1 criterion 1 is a placeholder: 'TBD'; refusing to approve",
                "#1 criterion 2 contains vague word 'better': 'Make it better.'; "
                "refusing to approve",
            ],
        )
        self.assertEqual(self.calls_for("issue", "edit"), [])
        self.assertEqual(self.calls_for("issue", "comment"), [])

    def test_refuses_non_feature(self):
        task = issue(10, "Task", DESIGN, ["status:todo"])
        self.serve_list([self.feature, task])
        self.serve_issue(task)
        out = self.run_cli("approve", "10", "--yes", "--repo", "test/repo")
        self.assertNotEqual(out.returncode, 0)
        self.assertIn("type:feature", out.stderr + out.stdout)

    def test_removes_needs_reapproval_when_present(self):
        self.feature["labels"].append(label("status:needs-reapproval"))
        self.serve_issue(self.feature)
        out = self.run_cli("approve", "1", "--yes", "--repo", "test/repo")
        self.assertEqual(out.returncode, 0, out.stderr)
        edit = self.calls_for("issue", "edit")[0]
        self.assertEqual(edit[edit.index("--remove-label") + 1], "status:needs-reapproval")


class CriteriaSealTest(unittest.TestCase):
    BODY = DESIGN + "## Acceptance criteria\n\n- [ ] `sdlc check` exits 0.\n"

    def state(self, body=None, approved_body=None, labels=None):
        body = self.BODY if body is None else body
        approved_body = body if approved_body is None else approved_body
        labels = labels or ("type:feature", "status:approved")
        seal = "Approved design sha256:%s\nApproved criteria sha256:%s" % (
            sdlc_issues.design_hash(approved_body),
            sdlc_issues.criteria_hash(approved_body),
        )
        feature = issue(1, "Feature", body, list(labels))
        feature["comments"] = [comment("sam", seal)]
        return sdlc_issues.approval_state(feature)

    def test_approved_when_both_hashes_match(self):
        approval = self.state()
        self.assertEqual(approval.state, "approved")
        self.assertEqual(approval.approved_criteria, sdlc_issues.criteria_hash(self.BODY))

    def test_checkbox_state_does_not_stale_the_seal(self):
        checked = self.BODY.replace("- [ ]", "- [x]")
        self.assertEqual(self.state(body=checked).state, "approved")

    def test_changed_criteria_text_is_stale(self):
        old = DESIGN + "## Acceptance criteria\n\n- [ ] `sdlc check` exits 0.\n"
        new = DESIGN + "## Acceptance criteria\n\n- [ ] `sdlc show` exits 0.\n"
        approval = self.state(body=new, approved_body=old)
        self.assertEqual(approval.state, "stale")
        self.assertEqual(approval.reason, "criteria changed since approval")
        self.assertNotEqual(approval.criteria, approval.approved_criteria)

    def test_changed_design_is_stale(self):
        old = DESIGN.replace("Use GitHub issues.", "Use a different tracker.") + CRITERIA
        approval = self.state(approved_body=old)
        self.assertEqual(approval.state, "stale")
        self.assertEqual(approval.reason, "design changed since approval")

    def test_one_line_approval_is_unsealed(self):
        feature = issue(1, "Feature", self.BODY,
                        ["type:feature", "status:approved"])
        feature["comments"] = [
            comment("sam", "Approved design sha256:%s" % DESIGN_SHA)
        ]
        approval = sdlc_issues.approval_state(feature)
        self.assertEqual(approval.state, "unsealed")
        self.assertIsNone(approval.approved_criteria)

    def test_approval_comment_parses_both_lines_only(self):
        feature = issue(1, "Feature", self.BODY, ["type:feature", "status:approved"])
        seal = "Approved design sha256:%s\nApproved criteria sha256:%s" % (
            DESIGN_SHA, sdlc_issues.criteria_hash(self.BODY)
        )
        feature["comments"] = [comment("sam", seal)]
        design, criteria, parsed = sdlc_issues.approval_comment(feature)
        self.assertEqual(design, DESIGN_SHA)
        self.assertEqual(criteria, sdlc_issues.criteria_hash(self.BODY))
        self.assertEqual(parsed["body"], seal)

        feature["comments"] = [comment("sam", "> %s" % seal.replace("\n", "\n> "))]
        self.assertEqual(sdlc_issues.approval_comment(feature), (None, None, None))


class NewTest(GhTest):
    def test_parses_printed_url_and_labels_the_code_repo(self):
        self.serve("create_url.txt", "https://github.com/test/repo/issues/7\n")
        out = self.run_cli(
            "new", "my-feature", "--repo", "acme/widget",
            "--criterion", "sdlc list exits 0.",
            "--criterion", "`sdlc check --features` exits 0.",
        )
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("#7", out.stdout)
        self.assertIn("https://github.com/test/repo/issues/7", out.stdout)
        create = self.calls_for("issue", "create")[0]
        self.assertEqual(create[create.index("--repo") + 1], "test/repo")
        for expected in ("type:feature", "repo:widget", "status:todo"):
            self.assertIn(expected, create)
        body = create[create.index("--body") + 1]
        self.assertIn("## Design", body)
        self.assertIn("## Plan", body)
        self.assertIn(
            "## Acceptance criteria\n\n- [ ] sdlc list exits 0.\n- [ ] `sdlc check --features` exits 0.",
            body,
        )
        self.assertEqual(create[create.index("--title") + 1], "my feature")

    def test_title_override(self):
        self.serve("create_url.txt", "https://github.com/test/repo/issues/8\n")
        out = self.run_cli(
            "new", "my-feature", "--repo", "acme/widget", "--title", "My Thing",
            "--criterion", "`sdlc show` prints the body.",
        )
        self.assertEqual(out.returncode, 0, out.stderr)
        create = self.calls_for("issue", "create")[0]
        self.assertEqual(create[create.index("--title") + 1], "My Thing")

    def test_refuses_without_a_criterion(self):
        out = self.run_cli("new", "my-feature", "--repo", "acme/widget")
        self.assertEqual(out.returncode, 1)
        self.assertIn("at least one --criterion", out.stderr)
        self.assertEqual(self.calls_for("issue", "create"), [])

    def test_refuses_an_empty_or_placeholder_criterion(self):
        for criterion in ("", "Pending", "TBD"):
            with self.subTest(criterion=criterion):
                out = self.run_cli(
                    "new", "my-feature", "--repo", "acme/widget", "--criterion", criterion
                )
                self.assertEqual(out.returncode, 1)
                self.assertIn("criterion 1", out.stderr)
                self.assertEqual(self.calls_for("issue", "create"), [])

    def test_refuses_a_vague_criterion(self):
        out = self.run_cli(
            "new", "my-feature", "--repo", "acme/widget",
            "--criterion", "Make the UI better.",
        )
        self.assertEqual(out.returncode, 1)
        self.assertIn("vague", out.stderr)
        self.assertEqual(
            out.stderr.strip(),
            "criterion 1 contains vague word 'better': 'Make the UI better.'",
        )

    def test_refuses_an_unobservable_criterion(self):
        out = self.run_cli(
            "new", "my-feature", "--repo", "acme/widget",
            "--criterion", "The system is reliable.",
        )
        self.assertEqual(out.returncode, 1)
        self.assertEqual(
            out.stderr.strip(),
            "criterion 1 is not observable (no command, path, symbol, URL, issue, "
            "number, or literal): 'The system is reliable.'",
        )
        self.assertEqual(self.calls_for("issue", "create"), [])

    def test_every_new_refusal_line(self):
        cases = (
            ((), "sdlc new needs at least one --criterion"),
            (("",), "criterion 1 is empty"),
            (("TBD",), "criterion 1 is a placeholder: 'TBD'"),
            (("Make the UI better.",),
             "criterion 1 contains vague word 'better': 'Make the UI better.'"),
            (("The system is reliable.",),
             "criterion 1 is not observable (no command, path, symbol, URL, issue, "
             "number, or literal): 'The system is reliable.'"),
        )
        for extra, expected in cases:
            with self.subTest(expected=expected):
                argv = ["new", "my-feature", "--repo", "acme/widget"]
                for criterion in extra:
                    argv += ["--criterion", criterion]
                out = self.run_cli(*argv)
                self.assertEqual(out.returncode, 1)
                self.assertEqual(out.stderr.strip(), expected)
                self.assertEqual(self.calls_for("issue", "create"), [])


class AcceptanceTest(unittest.TestCase):
    def body(self, section):
        return DESIGN + section

    def section(self, *items):
        return self.body(
            "## Acceptance criteria\n\n" + "".join("- [ ] %s\n" % item for item in items)
        )

    def problems(self, *items):
        return sdlc_issues.acceptance_problems(self.section(*items))

    def test_missing_empty_and_items_are_distinct(self):
        self.assertIsNone(sdlc_issues.acceptance_section(DESIGN))
        self.assertEqual(sdlc_issues.acceptance_items(DESIGN), None)
        empty = self.body("## Acceptance criteria\n\n")
        self.assertEqual(sdlc_issues.acceptance_items(empty), [])
        valid = self.body("## Acceptance criteria\n\n- [ ] sdlc check exits 0.\n- [x] old item.\n")
        self.assertEqual(
            sdlc_issues.acceptance_items(valid),
            [sdlc_issues.Acceptance(False, "sdlc check exits 0."), sdlc_issues.Acceptance(True, "old item.")],
        )

    def test_s1_exactly_one_section(self):
        codes = [problem.code for problem in self.problems()]
        self.assertNotIn("acceptance-missing", codes)
        duplicate = self.body(
            "## Acceptance criteria\n\n- [ ] `sdlc check` exits 0.\n\n"
            "## Acceptance criteria\n\n- [ ] `sdlc show` exits 0.\n"
        )
        self.assertEqual(
            [problem.code for problem in sdlc_issues.acceptance_problems(duplicate)],
            ["acceptance-duplicate"],
        )
        self.assertEqual(
            sdlc_issues.acceptance_problems(DESIGN)[0].code, "acceptance-missing"
        )

    def test_s2_at_least_one_item(self):
        problems = sdlc_issues.acceptance_problems(self.body("## Acceptance criteria\n\n"))
        self.assertEqual([problem.code for problem in problems], ["acceptance-empty"])
        self.assertEqual(problems[0].refusal, "has no acceptance criteria items")

    def test_s3_every_non_blank_line_is_a_checklist_item(self):
        body = self.body("## Acceptance criteria\n\nAll of the above.\n")
        problems = sdlc_issues.acceptance_problems(body)
        self.assertEqual([problem.code for problem in problems], ["acceptance-nonitem"])
        self.assertEqual(problems[0].detail, "non-checklist line 2: 'All of the above.'")
        self.assertEqual(
            problems[0].refusal,
            "'## Acceptance criteria' contains a non-checklist line 2: 'All of the above.'",
        )
        mixed = self.body(
            "## Acceptance criteria\n\n- [ ] `sdlc check` exits 0.\nAll of the above.\n"
        )
        self.assertIn(
            "acceptance-nonitem",
            [problem.code for problem in sdlc_issues.acceptance_problems(mixed)],
        )

    def test_s4_header_match_is_case_insensitive_and_flexible(self):
        for header in (
            "## Acceptance criteria",
            "## acceptance CRITERIA",
            "##   Acceptance   criteria   ",
        ):
            with self.subTest(header=header):
                body = DESIGN + header + "\n\n- [ ] `sdlc check` exits 0.\n"
                self.assertEqual(
                    sdlc_issues.acceptance_items(body),
                    [sdlc_issues.Acceptance(False, "`sdlc check` exits 0.")],
                )

    def test_v1_empty_is_rejected(self):
        for text in ("", "   "):
            with self.subTest(text=text):
                self.assertEqual(sdlc_issues.criterion_problem(text)[0], "empty")

    def test_v2_placeholder_set_is_rejected(self):
        for text in ("TBD", "TBA", "TBC", "TODO", "pending", "N/A", "none",
                     "to be determined", "...", "<criterion>", "{criterion}"):
            with self.subTest(text=text):
                self.assertEqual(sdlc_issues.criterion_problem(text)[0], "placeholder")

    def test_v3_each_vague_word_is_rejected(self):
        cases = {
            "better": "Make it better.",
            "robust": "Be robust.",
            "improve": "Improve the output.",
            "improved": "Improved output.",
            "improvement": "An improvement.",
            "reasonable": "A reasonable default.",
            "as needed": "Documented as needed.",
            "appropriate": "Appropriate behavior.",
            "proper": "Proper handling.",
            "properly": "Handle it properly.",
        }
        for word, text in cases.items():
            with self.subTest(word=word):
                code, detail = sdlc_issues.criterion_problem(text)
                self.assertEqual(code, "vague")
                self.assertIn("vague word", detail)

    def test_v3_masks_inline_code_fenced_code_urls_and_paths(self):
        self.assertIsNone(
            sdlc_issues.criterion_problem(
                "`improve` at https://example.com/improve and /srv/improve/thing"
            )
        )
        self.assertEqual(
            sdlc_issues.mask_vague("```\nimprove\n```\nkeep improve").strip(), "keep improve"
        )
        code, detail = sdlc_issues.criterion_problem("Use `improve` to improve output.")
        self.assertEqual(code, "vague")
        self.assertIn("'improve'", detail)

    def test_v4_every_anchor_form_passes(self):
        for text in (
            "`sdlc check --features` exits 0.",
            "https://github.com/smores56/ai-sdlc/issues/1426 is linked.",
            "Closes #1426.",
            "tests/reload.bats covers the reload.",
            "Pass --features.",
            "Exits 0.",
            "Wait 5 minutes.",
            "3 tests cover it.",
            "Prints 'ok'.",
            "Prints [ok].",
            "Edits sdlc_issues.py.",
            "Calls clean_env before start.",
            "Agents-dispatch refuses a slug a live session owns.",
            "Label status:done is applied.",
            "The reload is idle-gated — Verify: tests/reload.bats",
        ):
            with self.subTest(text=text):
                self.assertIsNone(sdlc_issues.criterion_problem(text))

    def test_v4_verify_clause_still_needs_an_anchor(self):
        code, _ = sdlc_issues.criterion_problem(
            "Never sends zellij keystrokes — Verify: read the diff"
        )
        self.assertEqual(code, "unobservable")

    def test_six_strings_that_passed_before_are_now_unobservable(self):
        for text in (
            "The system is reliable.",
            "The behavior is correct.",
            "Users will be happy.",
            "It works as expected.",
            "We handle all of the cases.",
            "Never sends zellij keystrokes — Verify: read the diff",
        ):
            with self.subTest(text=text):
                self.assertEqual(sdlc_issues.criterion_problem(text)[0], "unobservable")

    def test_v5_compound_is_only_a_warning(self):
        problems = self.problems("`sdlc check` exits 0; `sdlc show` prints the body.")
        self.assertEqual(len(problems), 1)
        self.assertEqual(problems[0].code, "acceptance-compound")
        self.assertEqual(problems[0].level, "warning")

    def test_criteria_hash_normalizes_checkbox_state(self):
        unchecked = self.section("`sdlc check` exits 0.")
        checked = self.body("## Acceptance criteria\n\n- [x] `sdlc check` exits 0.\n")
        self.assertEqual(
            sdlc_issues.criteria_hash(unchecked), sdlc_issues.criteria_hash(checked)
        )
        changed = self.section("`sdlc show` exits 0.")
        self.assertNotEqual(
            sdlc_issues.criteria_hash(unchecked), sdlc_issues.criteria_hash(changed)
        )
        self.assertIsNone(sdlc_issues.criteria_hash(DESIGN))

    def test_observable_statement_is_clean(self):
        self.assertIsNone(
            sdlc_issues.criterion_problem("sdlc check exits 0 on the backfilled registry.")
        )

    def test_a_path_named_etc_is_not_vague(self):
        self.assertIsNone(
            sdlc_issues.criterion_problem("`sha256sum /etc/selinux/policy` prints one hash.")
        )


class MirrorTest(unittest.TestCase):
    """The legacy body -> criteria mirror rule T3 applies (design section 2)."""

    def test_existing_section_is_the_first_source(self):
        body = DESIGN + "## Acceptance criteria\n\n- [x] `sdlc check` exits 0.\n"
        mirror = sdlc_issues.mirror_criteria(body)
        self.assertEqual(mirror.source, "`## Acceptance criteria` section")
        self.assertEqual(mirror.items, ["`sdlc check` exits 0."])
        self.assertEqual(mirror.problems, [])
        self.assertEqual(
            mirror.section, "## Acceptance criteria\n\n- [ ] `sdlc check` exits 0.\n"
        )

    def test_acceptance_paragraph_is_copied_and_split_on_semicolons(self):
        body = DESIGN + "Acceptance: `sdlc check` exits 0; `sdlc show` prints the body.\n"
        mirror = sdlc_issues.mirror_criteria(body)
        self.assertEqual(mirror.source, "`Acceptance:` paragraph")
        self.assertEqual(
            mirror.items, ["`sdlc check` exits 0", "`sdlc show` prints the body."]
        )
        self.assertEqual(mirror.problems, [])
        self.assertEqual(
            mirror.section,
            "## Acceptance criteria\n\n"
            "- [ ] `sdlc check` exits 0\n"
            "- [ ] `sdlc show` prints the body.\n",
        )

    def test_wrapped_acceptance_paragraph_keeps_the_wording(self):
        body = DESIGN + "Acceptance: `sdlc check` exits 0;\n`sdlc show` prints the body.\n"
        mirror = sdlc_issues.mirror_criteria(body)
        self.assertEqual(
            mirror.items, ["`sdlc check` exits 0", "`sdlc show` prints the body."]
        )

    def test_tests_sentence_is_the_last_source(self):
        body = DESIGN + "Tests: tests/reload.bats\n"
        mirror = sdlc_issues.mirror_criteria(body)
        self.assertEqual(mirror.source, "`Tests:`/`Verify:` sentence")
        self.assertEqual(mirror.items, ["tests/reload.bats"])
        self.assertEqual(mirror.problems, [])

    def test_verify_token_is_carried_only_when_the_body_names_it(self):
        body = DESIGN + "Acceptance: The reload is safe.\n\nTests: tests/reload.bats\n"
        mirror = sdlc_issues.mirror_criteria(body)
        self.assertEqual(
            mirror.items, ["The reload is safe. — Verify: tests/reload.bats"]
        )
        self.assertEqual(mirror.problems, [])
        bare = sdlc_issues.mirror_criteria(DESIGN + "Acceptance: The reload is safe.\n")
        self.assertEqual(
            [problem.code for problem in bare.problems], ["acceptance-unobservable"]
        )

    def test_unobservable_clause_refuses_the_mirror(self):
        mirror = sdlc_issues.mirror_criteria(
            DESIGN + "Acceptance: The system is reliable.\n"
        )
        self.assertIsNone(mirror.section)
        self.assertEqual(
            [problem.code for problem in mirror.problems], ["acceptance-unobservable"]
        )
        self.assertEqual(
            mirror.problems[0].detail,
            "criterion 1 is not observable (no command, path, symbol, URL, issue, "
            "number, or literal): 'The system is reliable.'",
        )

    def test_vague_clause_refuses_the_mirror(self):
        mirror = sdlc_issues.mirror_criteria(
            DESIGN + "Acceptance: Make the UI better.\n"
        )
        self.assertIsNone(mirror.section)
        self.assertEqual(
            [problem.code for problem in mirror.problems], ["acceptance-vague"]
        )
        self.assertIn("criterion 1 contains vague word 'better'", mirror.problems[0].detail)

    def test_placeholder_clause_refuses_the_mirror(self):
        mirror = sdlc_issues.mirror_criteria(DESIGN + "Acceptance: TBD\n")
        self.assertIsNone(mirror.section)
        self.assertEqual(
            [problem.code for problem in mirror.problems], ["acceptance-placeholder"]
        )

    def test_an_empty_clause_refuses_the_mirror(self):
        mirror = sdlc_issues.mirror_criteria(
            DESIGN + "Acceptance: `sdlc check` exits 0;;`sdlc show` exits 0.\n"
        )
        self.assertIsNone(mirror.section)
        self.assertEqual(mirror.problems[0].detail, "criterion 2 is empty")

    def test_no_legacy_source_refuses(self):
        mirror = sdlc_issues.mirror_criteria(DESIGN)
        self.assertIsNone(mirror.section)
        self.assertEqual(
            [problem.code for problem in mirror.problems], ["acceptance-missing"]
        )

    def test_replace_keeps_the_bytes_before_the_header(self):
        old = DESIGN + "## Acceptance criteria\n\n- [ ] old.\n\n## Notes\n\nkeep\n"
        section = "## Acceptance criteria\n\n- [ ] new.\n"
        out = sdlc_issues.replace_criteria(old, section)
        before = old[: old.index("## Acceptance criteria")]
        self.assertTrue(out.startswith(before))
        self.assertIn("- [ ] new.", out)
        self.assertNotIn("old.", out)
        self.assertIn("## Notes\n\nkeep", out)

    def test_replace_appends_after_plan(self):
        section = "## Acceptance criteria\n\n- [ ] `sdlc check` exits 0.\n"
        out = sdlc_issues.replace_criteria(DESIGN, section)
        self.assertTrue(out.startswith(DESIGN))
        self.assertTrue(out.endswith(section))

    def test_replace_inserts_before_a_later_section(self):
        body = DESIGN + "\n## Notes\n\nkeep\n"
        section = "## Acceptance criteria\n\n- [ ] `sdlc check` exits 0.\n"
        out = sdlc_issues.replace_criteria(body, section)
        self.assertLess(out.index("## Acceptance criteria"), out.index("## Notes"))
        self.assertIn("## Notes\n\nkeep", out)

    def test_mirror_never_checks_a_box(self):
        body = DESIGN + "## Acceptance criteria\n\n- [x] `sdlc check` exits 0.\n"
        mirror = sdlc_issues.mirror_criteria(body)
        self.assertEqual(
            mirror.section, "## Acceptance criteria\n\n- [ ] `sdlc check` exits 0.\n"
        )


class CheckFeaturesTest(GhTest):
    def check(self):
        return self.run_cli("check", "--features")

    def serve_acceptance(self, section, labels=("type:feature", "status:todo")):
        self.serve_feature(todo_feature(body=DESIGN + section, labels=list(labels)))

    def test_missing_section_is_an_error(self):
        self.serve_feature(todo_feature(body=DESIGN))
        out = self.check()
        self.assertEqual(out.returncode, 1)
        self.assertIn("error  acceptance-missing  #1", out.stdout)
        self.assertIn("1 error(s)", out.stderr)

    def test_empty_section_is_an_error(self):
        self.serve_acceptance("## Acceptance criteria\n\n")
        out = self.check()
        self.assertEqual(out.returncode, 1)
        self.assertIn("error  acceptance-empty  #1", out.stdout)

    def test_duplicate_section_is_an_error(self):
        self.serve_acceptance(
            "## Acceptance criteria\n\n- [ ] `sdlc check` exits 0.\n\n"
            "## Acceptance criteria\n\n- [ ] `sdlc show` exits 0.\n"
        )
        out = self.check()
        self.assertEqual(out.returncode, 1)
        self.assertIn("error  acceptance-duplicate  #1", out.stdout)

    def test_nonitem_line_is_an_error(self):
        self.serve_acceptance("## Acceptance criteria\n\nAll of the above.\n")
        out = self.check()
        self.assertEqual(out.returncode, 1)
        self.assertIn(
            "error  acceptance-nonitem  #1: non-checklist line 2: 'All of the above.'",
            out.stdout,
        )

    def test_vague_item_is_an_error(self):
        self.serve_acceptance("## Acceptance criteria\n\n- [ ] Improve the tooling.\n")
        out = self.check()
        self.assertEqual(out.returncode, 1)
        self.assertIn("error  acceptance-vague  #1", out.stdout)
        self.assertIn("Improve", out.stdout)

    def test_placeholder_item_is_an_error(self):
        self.serve_acceptance("## Acceptance criteria\n\n- [ ] Pending\n")
        out = self.check()
        self.assertEqual(out.returncode, 1)
        self.assertIn("error  acceptance-placeholder  #1", out.stdout)

    def test_unobservable_item_is_an_error(self):
        self.serve_acceptance("## Acceptance criteria\n\n- [ ] The system is reliable.\n")
        out = self.check()
        self.assertEqual(out.returncode, 1)
        self.assertIn(
            "error  acceptance-unobservable  #1: item 1 is not observable "
            "(no command, path, symbol, URL, issue, number, or literal): "
            "'The system is reliable.'",
            out.stdout,
        )

    def test_compound_item_only_warns(self):
        self.serve_acceptance(
            "## Acceptance criteria\n\n"
            "- [ ] `sdlc check` exits 0; `sdlc show` prints the body.\n"
        )
        out = self.check()
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn(
            "warning  acceptance-compound  #1: item 1 joins multiple claims with ';'",
            out.stdout,
        )
        self.assertIn("ok: 1 feature(s)", out.stdout)

    def test_unsealed_legacy_approval_only_warns(self):
        feature = todo_feature(
            comments=(comment("sam", "Approved design sha256:%s" % DESIGN_SHA),)
        )
        self.serve_feature(feature)
        out = self.check()
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn(
            "warning  acceptance-unsealed  #1: approval has no criteria hash (legacy)",
            out.stdout,
        )
        self.assertIn("ok: 1 feature(s)", out.stdout)

    def test_valid_criteria_are_clean(self):
        self.serve_acceptance(
            "## Acceptance criteria\n\n"
            "- [ ] sdlc check exits 0 on the backfilled registry.\n"
            "- [x] tests/fixtures/registry.bats is in the repository.\n"
        )
        out = self.check()
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(out.stdout.strip(), "ok: 1 feature(s)")

    def test_unchecked_criteria_on_a_done_feature_are_an_error(self):
        self.serve_acceptance(
            "## Acceptance criteria\n\n- [ ] sdlc check exits 0.\n",
            labels=("type:feature", "status:done"),
        )
        out = self.check()
        self.assertEqual(out.returncode, 1)
        self.assertIn("error  acceptance-unchecked  #1", out.stdout)
        self.assertIn("1 of 1 criteria unchecked", out.stdout)

    def test_checked_criteria_on_a_done_feature_are_clean(self):
        self.serve_acceptance(
            "## Acceptance criteria\n\n- [x] sdlc check exits 0.\n",
            labels=("type:feature", "status:done"),
        )
        out = self.check()
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(out.stdout.strip(), "ok: 1 feature(s)")

    def test_canceled_features_are_ignored(self):
        self.serve_acceptance("", labels=("type:feature", "status:canceled"))
        out = self.check()
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(out.stdout.strip(), "ok: 0 feature(s)")


class TaskTest(GhTest):
    def setUp(self):
        super().setUp()
        body = DESIGN + "\n- [ ] T2: Wire (#12)\n\n" + CRITERIA
        self.serve_feature(
            approved_feature(
                body=body,
                comments=[comment("sam", "Approved design sha256:%s" % sdlc_issues.design_hash(body))],
                sub_issues=(sub(10, "T1: Build"), sub(12, "T2: Wire")),
            )
        )
        self.serve("create_url.txt", "https://github.com/test/repo/issues/13\n")

    def test_task_add_sets_parent_and_translates_labels(self):
        out = self.run_cli("task", "add", "1", "T3: Test", "--needs", "T1,T2")
        self.assertEqual(out.returncode, 0, out.stderr)
        create = self.calls_for("issue", "create")[0]
        self.assertEqual(create[create.index("--parent") + 1], "1")
        blocked = [create[i + 1] for i, arg in enumerate(create) if arg == "--blocked-by"]
        self.assertEqual(blocked, ["10,12"])
        self.assertIn("status:todo", create)
        self.assertEqual(create[create.index("--title") + 1], "T3: Test")
        self.assertIn("#13", out.stdout)

    def test_task_add_accepts_issue_numbers(self):
        out = self.run_cli("task", "add", "1", "T4: More", "--needs", "10,#12")
        self.assertEqual(out.returncode, 0, out.stderr)
        create = self.calls_for("issue", "create")[0]
        blocked = [create[i + 1] for i, arg in enumerate(create) if arg == "--blocked-by"]
        self.assertEqual(blocked, ["10,12"])

    def test_task_add_rejects_unknown_label(self):
        out = self.run_cli("task", "add", "1", "T9: Nope", "--needs", "T8")
        self.assertNotEqual(out.returncode, 0)
        self.assertIn("T8", out.stderr)
        self.assertEqual(self.calls_for("issue", "create"), [])

    def test_task_start_swaps_the_lifecycle_label(self):
        self.serve_issue(issue(10, "T1: Build", labels=["status:todo"]))
        out = self.run_cli("task", "start", "10")
        self.assertEqual(out.returncode, 0, out.stderr)
        edit = self.calls_for("issue", "edit")[0]
        self.assertEqual(edit[edit.index("--add-label") + 1], "status:in-progress")
        self.assertIn("status:todo", edit)
        self.assertEqual(self.calls_for("issue", "close"), [])

    def test_task_done_closes_the_issue(self):
        self.serve_issue(issue(10, "T1: Build", labels=["status:in-progress"]))
        out = self.run_cli("task", "done", "10")
        self.assertEqual(out.returncode, 0, out.stderr)
        edit = self.calls_for("issue", "edit")[0]
        self.assertEqual(edit[edit.index("--add-label") + 1], "status:done")
        self.assertIn("status:in-progress", edit)
        self.assertEqual(len(self.calls_for("issue", "close")), 1)

    def test_task_cancel_closes_the_issue(self):
        self.serve_issue(issue(10, "T1: Build", labels=["status:todo"]))
        out = self.run_cli("task", "cancel", "10")
        self.assertEqual(out.returncode, 0, out.stderr)
        edit = self.calls_for("issue", "edit")[0]
        self.assertEqual(edit[edit.index("--add-label") + 1], "status:canceled")
        self.assertEqual(len(self.calls_for("issue", "close")), 1)

    def serve_dependency_case(self, blocked_by=(), blockers=()):
        self.serve_issue(
            issue(10, "T1: Build", labels=["status:todo"], blocked_by=list(blocked_by))
        )
        self.serve_issue(issue(12, "T2: Wire", labels=["status:todo"]))
        for number in blockers:
            self.serve_issue(issue(number, "T%d: Extra" % number, labels=["status:todo"]))

    def test_task_edit_sets_blocked_by_from_a_label(self):
        self.serve_dependency_case()
        out = self.run_cli("task", "edit", "10", "--needs", "T2")
        self.assertEqual(out.returncode, 0, out.stderr)
        edit = self.calls_for("issue", "edit")[0]
        self.assertEqual(
            [edit[i + 1] for i, arg in enumerate(edit) if arg == "--add-blocked-by"], ["12"]
        )
        self.assertNotIn("--remove-blocked-by", edit)
        self.assertIn("blocked_by=[12]", out.stdout)
        status = self.run_cli("status", "1", "--repo", "test/repo")
        self.assertIn("#10 [blocked] T1: Build blocked_by=[12]", status.stdout)

    def test_task_edit_replaces_the_edges(self):
        self.serve_dependency_case(blocked_by=[sub(11, "T0: Prior"), sub(12, "T2: Wire")])
        out = self.run_cli("task", "edit", "10", "--needs", "12")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(
            self.calls_for("issue", "edit"),
            [["issue", "edit", "10", "--repo", "test/repo", "--remove-blocked-by", "11"]],
        )

    def test_task_edit_adds_one_edge_and_keeps_the_others(self):
        self.serve_dependency_case(blocked_by=[sub(12, "T2: Wire")], blockers=(14,))
        out = self.run_cli("task", "edit", "10", "--needs", "12,14")
        self.assertEqual(out.returncode, 0, out.stderr)
        edits = self.calls_for("issue", "edit")
        self.assertEqual(len(edits), 1)
        self.assertEqual(
            [edits[0][i + 1] for i, arg in enumerate(edits[0]) if arg == "--add-blocked-by"],
            ["14"],
        )
        self.assertNotIn("--remove-blocked-by", edits[0])

    def test_task_edit_refuses_a_cycle(self):
        # 10 is blocked by 12, so 12 cannot be blocked by 10.
        self.serve_dependency_case(blocked_by=[sub(12, "T2: Wire")])
        for token in ("10", "12"):
            with self.subTest(token=token):
                out = self.run_cli("task", "edit", "12", "--needs", token)
                self.assertEqual(out.returncode, 1)
                self.assertIn("cycle", out.stderr)
                self.assertEqual(self.calls_for("issue", "edit"), [])

    def test_task_edit_refuses_an_issue_that_is_not_a_task(self):
        self.serve_dependency_case()
        out = self.run_cli("task", "edit", "99", "--needs", "10")
        self.assertEqual(out.returncode, 1)
        self.assertIn("#99 is not a task", out.stderr)
        self.assertEqual(self.calls_for("issue", "edit"), [])

    def test_task_edit_needs_a_change(self):
        self.serve_dependency_case()
        out = self.run_cli("task", "edit", "10")
        self.assertEqual(out.returncode, 1)
        self.assertIn("--needs or --title", out.stderr)

    def test_task_edit_retitles_without_touching_the_edges(self):
        self.serve_dependency_case(blocked_by=[sub(12, "T2: Wire")])
        out = self.run_cli("task", "edit", "10", "--title", "T1: Build it")
        self.assertEqual(out.returncode, 0, out.stderr)
        edit = self.calls_for("issue", "edit")[0]
        self.assertEqual(edit[edit.index("--title") + 1], "T1: Build it")
        self.assertNotIn("--add-blocked-by", edit)
        self.assertNotIn("--remove-blocked-by", edit)
        status = self.run_cli("status", "1", "--repo", "test/repo")
        self.assertIn("#10 [blocked] T1: Build it blocked_by=[12]", status.stdout)

    def test_next_reflects_a_new_edge(self):
        self.serve_dependency_case()
        first = self.run_cli("next", "1", "--repo", "test/repo")
        self.assertIn("#10", first.stdout)
        out = self.run_cli("task", "edit", "10", "--needs", "12")
        self.assertEqual(out.returncode, 0, out.stderr)
        after = self.run_cli("next", "1", "--repo", "test/repo")
        self.assertEqual(after.returncode, 0, after.stderr)
        self.assertIn("#12", after.stdout)

    def test_task_add_translates_a_suffixed_label(self):
        self.serve_feature(
            approved_feature(sub_issues=(sub(10, "T1: Build"), sub(15, "T2b: Prove")))
        )
        out = self.run_cli("task", "add", "1", "T3: Test", "--needs", "T2b")
        self.assertEqual(out.returncode, 0, out.stderr)
        create = self.calls_for("issue", "create")[0]
        self.assertEqual(
            [create[i + 1] for i, arg in enumerate(create) if arg == "--blocked-by"], ["15"]
        )


class FeatureTerminalTest(GhTest):
    def setUp(self):
        super().setUp()
        self.serve_feature(todo_feature())

    def test_complete_sets_done_and_closes(self):
        out = self.run_cli("complete", "1")
        self.assertEqual(out.returncode, 0, out.stderr)
        edit = self.calls_for("issue", "edit")[0]
        self.assertEqual(edit[edit.index("--add-label") + 1], "status:done")
        self.assertEqual(len(self.calls_for("issue", "close")), 1)

    def test_complete_refuses_open_tasks(self):
        self.serve_feature(todo_feature(sub_issues=(sub(10, "T1: Build"),)))
        self.serve_issue(issue(10, "T1: Build", labels=["status:todo"]))
        out = self.run_cli("complete", "1")
        self.assertNotEqual(out.returncode, 0)
        self.assertIn("open task", out.stderr + out.stdout)
        self.assertEqual(self.calls_for("issue", "close"), [])

    def test_cancel_sets_canceled_and_closes(self):
        out = self.run_cli("cancel", "1")
        self.assertEqual(out.returncode, 0, out.stderr)
        edit = self.calls_for("issue", "edit")[0]
        self.assertEqual(edit[edit.index("--add-label") + 1], "status:canceled")
        self.assertEqual(len(self.calls_for("issue", "close")), 1)


class RevdiffExportTest(unittest.TestCase):
    def test_parses_line_and_range_anchors(self):
        notes = sdlc_issues.parse_revdiff_annotations(EXPORT)
        self.assertEqual(notes[0].file, "issue-1.md")
        self.assertEqual((notes[0].start, notes[0].end), (7, None))
        self.assertEqual((notes[1].start, notes[1].end), (13, 15))
        self.assertEqual(notes[0].text, "Make this a link.")

    def test_parses_file_level_and_multiline_annotations(self):
        notes = sdlc_issues.parse_revdiff_annotations(FILE_EXPORT)
        self.assertEqual((notes[0].start, notes[0].end), (None, None))
        self.assertEqual(notes[0].text, "Body is long.")
        self.assertEqual(notes[1].text, "first\nsecond")

    def test_parses_diff_line_types(self):
        text = "## a.go:1 (-)\nremoved\n\n## a.go:2 (+)\nadded\n"
        notes = sdlc_issues.parse_revdiff_annotations(text)
        self.assertEqual([(note.start, note.text) for note in notes], [(1, "removed"), (2, "added")])

    def test_ignores_text_before_the_first_header(self):
        self.assertEqual(sdlc_issues.parse_revdiff_annotations("nothing here\n"), [])

    def test_preserves_blank_lines_inside_a_note(self):
        text = "## a.md:3 ( )\nfirst\n\nsecond paragraph\n"
        notes = sdlc_issues.parse_revdiff_annotations(text)
        self.assertEqual(notes[0].text, "first\n\nsecond paragraph")

    def test_unescapes_body_lines_that_look_like_headers(self):
        text = "## a.md:3 ( )\n ## not a record\n  ## pre-indented\n"
        notes = sdlc_issues.parse_revdiff_annotations(text)
        self.assertEqual(notes[0].text, "## not a record\n ## pre-indented")


class ReviewRenderTest(unittest.TestCase):
    def note(self, start=7, end=None, text="Make this a link."):
        return sdlc_issues.ReviewNote("issue-1.md", start, end, text)

    def test_quotes_the_anchored_body_lines(self):
        text = sdlc_issues.render_review(1, "Title", DESIGN, [self.note()])
        self.assertIn("## Review — #1 Title", text)
        self.assertIn("design sha256:%s" % DESIGN_SHA[:12], text)
        self.assertIn("### line 7", text)
        self.assertIn("> Use GitHub issues.", text)
        self.assertIn("<!-- sdlc-review:n1:", text)

    def test_quotes_ranges(self):
        text = sdlc_issues.render_review(
            1, "Title", DESIGN, [self.note(start=13, end=15, text="Split it.")]
        )
        self.assertIn("> ## Plan", text)
        self.assertIn("> - [ ] T1: Build", text)

    def test_skips_markers_already_posted(self):
        note = self.note()
        marker = sdlc_issues.review_marker(1, note, DESIGN.split("\n"))
        self.assertEqual(sdlc_issues.render_review(1, "Title", DESIGN, [note], {marker}), "")

    def test_marker_is_stable_for_the_same_anchor_and_text(self):
        self.assertEqual(
            sdlc_issues.review_marker(1, self.note()),
            sdlc_issues.review_marker(1, self.note()),
        )

    def test_marker_ignores_line_shift_but_tracks_content(self):
        body = "x\ny\nsame\nsame\n"
        lines = body.split("\n")
        first = sdlc_issues.ReviewNote("f", 3, None, "note")
        shifted = sdlc_issues.ReviewNote("f", 4, None, "note")
        self.assertEqual(
            sdlc_issues.review_marker(1, first, lines),
            sdlc_issues.review_marker(1, shifted, lines),
        )
        changed = "x\ny\nchanged\nsame\n"
        self.assertNotEqual(
            sdlc_issues.review_marker(1, first, lines),
            sdlc_issues.review_marker(1, first, changed.split("\n")),
        )


class ReviewCliTest(GhTest):
    def setUp(self):
        super().setUp()
        self.serve_issue(approved_feature())
        self.fakes()

    def export(self, text=EXPORT):
        self.serve("revdiff-export.md", text)

    def posted(self):
        with open(os.path.join(self.state, "last-comment.md")) as fh:
            return fh.read()

    def test_hands_the_body_to_revdiff_on_stdin(self):
        self.export()
        self.run_cli("review", "1")
        args = self.recorded("revdiff.jsonl")[0]
        self.assertIn("--stdin", args)
        self.assertIn("--no-tree", args)
        self.assertIn("--wrap", args)
        self.assertEqual(args[args.index("--stdin-name") + 1], "issue-1.md")
        with open(os.path.join(self.state, "reviewed-body.md")) as fh:
            self.assertEqual(fh.read(), approved_feature()["body"])

    def test_posts_one_aggregated_comment_with_quotes(self):
        self.export()
        out = self.run_cli("review", "1")
        self.assertEqual(out.returncode, 0, out.stderr)
        body = self.posted()
        self.assertIn("## Review — #1", body)
        self.assertIn("> Use GitHub issues.", body)
        self.assertIn("> ## Plan", body)
        self.assertIn("design sha256:%s" % DESIGN_SHA[:12], body)
        self.assertEqual(len(self.calls_for("issue", "comment")), 1)
        self.assertIn("tell the agent", out.stdout)

    def test_dry_run_prints_without_posting(self):
        self.export()
        out = self.run_cli("review", "1", "--dry-run")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("> Use GitHub issues.", out.stdout)
        self.assertEqual(self.calls_for("issue", "comment"), [])

    def test_no_comments_does_not_post(self):
        out = self.run_cli("review", "1")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("no review notes", out.stdout)
        self.assertEqual(self.calls_for("issue", "comment"), [])

    def test_accepts_exit_code_10_for_annotations(self):
        self.export()
        self.serve("revdiff-exit.txt", "10")
        out = self.run_cli("review", "1")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("> Use GitHub issues.", self.posted())

    def test_rejects_anchors_when_the_body_parsed_as_a_diff(self):
        self.export("## foo.go:1 (-)\nwhy?\n")
        out = self.run_cli("review", "1")
        self.assertNotEqual(out.returncode, 0)
        self.assertIn("parsed as a diff", out.stderr)
        self.assertEqual(self.calls_for("issue", "comment"), [])

    def test_ignores_revdiff_output_env(self):
        self.export()
        with mock.patch.dict(os.environ, {"REVDIFF_OUTPUT": "/tmp/revdiff-should-not-write"}):
            out = self.run_cli("review", "1")
        self.assertEqual(out.returncode, 0, out.stderr)
        with open(os.path.join(self.state, "revdiff-env.json")) as fh:
            self.assertIsNone(json.load(fh)["REVDIFF_OUTPUT"])

    def test_second_run_skips_markers_already_posted(self):
        self.export()
        self.run_cli("review", "1")
        posted = self.posted()
        self.serve_issue(approved_feature(comments=(comment("sam", posted),)))
        self.reset_calls()
        out = self.run_cli("review", "1")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("no new review notes", out.stdout)
        self.assertEqual(self.calls_for("issue", "comment"), [])


class UsageTest(GhTest):
    def test_bare_sdlc_prints_usage(self):
        out = self.run_cli()
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("usage: sdlc", out.stdout)
class CommentCliTest(GhTest):
    def setUp(self):
        super().setUp()
        self.serve_feature(todo_feature())
        self.fakes()

    def test_comment_opens_the_editor(self):
        out = self.run_cli("comment", "1")
        self.assertEqual(out.returncode, 0, out.stderr)
        call = self.calls_for("issue", "comment")[0]
        self.assertIn("--editor", call)

    def test_comment_requires_a_feature(self):
        out = self.run_cli("comment")
        self.assertNotEqual(out.returncode, 0)
        self.assertIn("required", out.stderr)


class CleanTest(unittest.TestCase):
    def test_clean_strips_control_characters_and_keeps_whitespace(self):
        self.assertEqual(sdlc_issues.clean("a\x1b[31mb\nc\t"), "a[31mb\nc\t")

    def test_clean_strips_bidi_and_zero_width_characters(self):
        self.assertEqual(sdlc_issues.clean("a\u202eb\u200bc"), "abc")

    def test_one_line_removes_layout_characters(self):
        self.assertEqual(sdlc_issues.one_line("a\tb\nc\r"), "a b c ")

    def test_path_row_cleans_the_title(self):
        row = sdlc_issues.path_row(issue(1, "bad\x1b[31mtitle", labels=["repo:nix-config"]))
        self.assertNotIn("\x1b", row)


class EntryPointTest(unittest.TestCase):
    def test_the_console_script_target_is_an_importable_callable(self):
        with open(os.path.join(MODULE_DIR, "pyproject.toml"), "rb") as fh:
            scripts = tomllib.load(fh)["project"]["scripts"]
        module_name, _, attr = scripts["sdlc"].partition(":")
        entry = getattr(importlib.import_module(module_name), attr)
        self.assertTrue(callable(entry))


if __name__ == "__main__":
    unittest.main()


class TransitionRefusalTest(GhTest):
    """The refusals the old keymap owned still live with the CLI."""

    def test_a_task_verb_refuses_a_feature(self):
        self.serve_issue(issue(5, "A feature", labels=["type:feature", "status:approved"]))
        out = self.run_cli("task", "start", "5")
        self.assertNotEqual(out.returncode, 0)
        self.assertIn("not a task", out.stderr)

    def test_a_feature_verb_refuses_a_task(self):
        self.serve_issue(issue(6, "A task", labels=["status:todo"]))
        out = self.run_cli("cancel", "6")
        self.assertNotEqual(out.returncode, 0)
        self.assertIn("not a feature", out.stderr)

    def test_a_closed_issue_is_refused(self):
        self.serve_issue(issue(7, "Done task", labels=["status:done"], state="CLOSED"))
        out = self.run_cli("task", "start", "7")
        self.assertNotEqual(out.returncode, 0)
        self.assertIn("CLOSED", out.stderr)


class TreeApprovalTest(GhTest):
    def setUp(self):
        super().setUp()
        self.tree = os.path.join(self.root, "tree")
        os.makedirs(os.path.join(self.tree, "features"))
        self.write_tree("flow.toml", "[repos]\n")

    def write_tree(self, rel, text):
        path = os.path.join(self.tree, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as fh:
            fh.write(text)
        return path

    def write_feature(self, slug="fast", extra=""):
        text = (
            '+++\n'
            'id = "feature:%s"\n'
            'title = "Fast path"\n'
            'status = "active"\n'
            '%s'
            '+++\n\n'
            '## Delta\n\nDo the thing.\n'
            % (slug, extra)
        )
        return self.write_tree("features/%s/feature.md" % slug, text)

    def read_bytes(self, path):
        with open(path, "rb") as fh:
            return fh.read()

    def approve_cli(self, slug="fast", extra_env=None):
        env = {"AI_SDLC_STATE": self.tree}
        env.update(extra_env or {})
        return self.run_cli("approve", slug, "--yes", extra_env=env)

    def read_approval(self, slug="fast"):
        _, feature = sdlc_issues.resolve_tree_feature(slug, self.tree)
        return sdlc_issues.tree_approval_state(feature)

    def write_task(self, slug, status):
        text = (
            '+++\n'
            'id = "task:%s"\n'
            'title = "Task %s"\n'
            'status = "%s"\n'
            'feature = "feature:fast"\n'
            '+++\n\n'
            'Verify: `sdlc next` exits 0.\n'
            % (slug, slug, status)
        )
        return self.write_tree("features/fast/tasks/%s.md" % slug, text)

    def test_approve_writes_a_record_the_reader_calls_approved(self):
        path = self.write_feature()
        out = self.approve_cli()
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("feature:fast", out.stdout)
        data, body = flow.parse(path)
        self.assertIn("at", data["approval"])
        self.assertEqual(body, "## Delta\n\nDo the thing.")
        approval = self.read_approval()
        self.assertEqual(approval.state, "approved")
        self.assertIsNone(approval.approver)

    def test_an_approval_table_is_a_cli_error_and_leaves_the_file_unchanged(self):
        path = self.write_feature(extra="[approval]\nvalue = 1\n")
        before = self.read_bytes(path)
        out = self.approve_cli()
        self.assertEqual(out.returncode, 1)
        self.assertIn(path, out.stderr)
        self.assertNotIn("Traceback", out.stderr)
        self.assertEqual(self.read_bytes(path), before)

    def test_approve_releases_proposed_tasks_and_leaves_a_done_task(self):
        self.write_feature()
        proposed = [self.write_task("a", "proposed"), self.write_task("b", "proposed")]
        done = self.write_task("c", "done")
        out = self.approve_cli()
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("released 2 task(s)", out.stdout)
        for path in proposed:
            data, _ = flow.parse(path)
            self.assertEqual(data["status"], "todo")
        data, _ = flow.parse(done)
        self.assertEqual(data["status"], "done")

    def test_approve_says_it_wrote_the_tree(self):
        self.write_feature()
        out = self.approve_cli()
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("approved feature:fast at ", out.stdout)
        self.assertIn("(tree; pass --repo for the GitHub issue)", out.stdout)

    def test_reader_reports_missing_without_a_record(self):
        self.write_feature()
        approval = self.read_approval()
        self.assertEqual(approval.state, "missing")
        self.assertIsNone(approval.approver)

    def test_reader_reports_missing_for_a_malformed_record(self):
        for extra in (
            "approval = { at = 7 }\n",
            'approval = "2026-12-07T12:00:00+00:00"\n',
            'approval = { at = "not a date" }\n',
        ):
            with self.subTest(extra=extra):
                self.write_feature(extra=extra)
                approval = self.read_approval()
                self.assertEqual(approval.state, "missing")

    def test_reader_reports_the_last_commit_approver(self):
        path = self.write_feature()
        env = dict(
            os.environ,
            GIT_AUTHOR_NAME="Sam",
            GIT_AUTHOR_EMAIL="sam@example.com",
            GIT_COMMITTER_NAME="Sam",
            GIT_COMMITTER_EMAIL="sam@example.com",
            GIT_AUTHOR_DATE="2026-12-07T12:00:00+00:00",
            GIT_COMMITTER_DATE="2026-12-07T12:00:00+00:00",
        )
        subprocess.run(["git", "-C", self.tree, "init", "-q"], check=True, env=env)
        subprocess.run(["git", "-C", self.tree, "add", path], check=True, env=env)
        subprocess.run(["git", "-C", self.tree, "commit", "-qm", "state"], check=True, env=env)
        self.assertEqual(self.read_approval().approver, "Sam 2026-12-07")

    def test_refusals_leave_the_feature_byte_identical(self):
        path = self.write_feature()
        before = self.read_bytes(path)
        out = self.approve_cli("nope")
        self.assertEqual(out.returncode, 1)
        self.assertIn("no feature", out.stderr)
        self.assertEqual(self.read_bytes(path), before)

        bare = os.path.join(self.root, "bare")
        os.makedirs(bare)
        out = self.approve_cli("fast", extra_env={"AI_SDLC_STATE": bare})
        self.assertEqual(out.returncode, 1)
        self.assertIn("no state tree", out.stderr)
        self.assertEqual(self.read_bytes(path), before)

    def test_ambiguous_key_is_refused(self):
        self.write_feature("fast")
        self.write_feature("feature:fast")
        with self.assertRaises(sdlc_issues.CliError) as caught:
            sdlc_issues.resolve_tree_feature("feature:fast", self.tree)
        self.assertIn("ambiguous", str(caught.exception))

    def test_repo_flag_keeps_the_github_path_and_leaves_the_tree_alone(self):
        path = self.write_feature()
        before = self.read_bytes(path)
        self.serve_feature(todo_feature(title="Fast path"))
        out = self.run_cli(
            "approve", "fast", "--yes", "--repo", "test/repo",
            extra_env={"AI_SDLC_STATE": self.tree},
        )
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(len(self.calls_for("issue", "edit")), 1)
        self.assertEqual(self.read_bytes(path), before)


class TreeReadTest(GhTest):
    """`list`, `show`, `status`, and `next` read the state tree with no gh."""

    def setUp(self):
        super().setUp()
        self.tree = os.path.join(self.root, "tree")
        os.makedirs(os.path.join(self.tree, "features"))
        self.write_tree("flow.toml", "[repos]\n")
        self.alpha_path = self.write_feature("alpha", "Alpha feature")
        self.fast_path = self.write_feature("fast", "Fast path")
        self.unapproved_path = self.write_feature(
            "unapproved", "Unapproved feature", approved=False)
        self.write_task("alpha", "01-build", "alpha-build", "Alpha build", "todo")
        self.wire_path = self.write_task(
            "fast", "01-wire", "wire", "Wire it", "todo", blocked_by=("task:build",))
        self.build_path = self.write_task("fast", "02-build", "build", "Build it", "todo")

    def write_tree(self, rel, text):
        path = os.path.join(self.tree, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as fh:
            fh.write(text)
        return path

    def write_feature(self, slug, title, approved=True, status="active"):
        approval = 'approval = { at = "2026-12-06T10:00:00+00:00" }\n' if approved else ""
        text = (
            '+++\n'
            'id = "feature:%s"\n'
            'title = "%s"\n'
            'status = "%s"\n'
            'targets = ["design:state-system"]\n'
            '%s'
            '+++\n\n'
            '## Delta\n\nDo the thing.\n\n'
            '## Acceptance criteria\n\n- [ ] `sdlc next` prints a task.\n'
            % (slug, title, status, approval)
        )
        return self.write_tree("features/%s/feature.md" % slug, text)

    def write_task(self, slug, name, task_id, title, status, blocked_by=()):
        blockers = "".join('blocked_by = ["%s"]\n' % ref for ref in blocked_by)
        text = (
            '+++\n'
            'id = "task:%s"\n'
            'title = "%s"\n'
            'status = "%s"\n'
            'feature = "feature:%s"\n'
            '%s'
            '+++\n\n'
            'Verify: `sdlc next` exits 0.\n'
            % (task_id, title, status, slug, blockers)
        )
        return self.write_tree("features/%s/tasks/%s.md" % (slug, name), text)

    def tree_cli(self, *args):
        return self.run_cli(
            *args, extra_env={"AI_SDLC_STATE": self.tree, "SDLC_REPO": ""})

    def fixture_bytes(self):
        found = {}
        for directory, _, names in os.walk(self.tree):
            for name in names:
                path = os.path.join(directory, name)
                with open(path, "rb") as fh:
                    found[path] = fh.read()
        return found

    def test_an_exported_sdlc_repo_does_not_force_the_github_ledger(self):
        # The shell exports SDLC_REPO for unrelated scripts; the decision makes
        # a resolving tree the source, so only --repo may force GitHub.
        out = self.run_cli("list", extra_env={"AI_SDLC_STATE": self.tree})
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("feature:alpha", out.stdout)

    def test_list_human_names_the_tree_id_and_approval(self):
        out = self.tree_cli("list")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(
            out.stdout.strip().splitlines(),
            [
                "feature:alpha [active+approved] Alpha feature",
                "feature:fast [active+approved] Fast path",
                "feature:unapproved [active+unapproved] Unapproved feature",
            ],
        )

    def test_list_path_rows_match_the_github_shape(self):
        out = self.tree_cli("list", "--format", "path")
        self.assertEqual(out.returncode, 0, out.stderr)
        rows = [line.split("\t") for line in out.stdout.strip().splitlines()]
        self.assertEqual(rows, [
            ["feature:alpha", "Alpha feature", "active", self.alpha_path],
            ["feature:fast", "Fast path", "active", self.fast_path],
            ["feature:unapproved", "Unapproved feature", "active", self.unapproved_path],
        ])

    def test_list_json_rows_carry_id_and_null_github_fields(self):
        out = self.tree_cli("list", "--format", "json")
        self.assertEqual(out.returncode, 0, out.stderr)
        rows = json.loads(out.stdout)
        self.assertEqual([row["id"] for row in rows],
                         ["feature:alpha", "feature:fast", "feature:unapproved"])
        for row in rows:
            self.assertIsNone(row["number"])
            self.assertIsNone(row["url"])
            self.assertIsNone(row["repo"])
            self.assertIsNone(row["state"])
        self.assertEqual(rows[0]["status"], "active")
        self.assertEqual(rows[0]["approval"], "approved")
        self.assertEqual(rows[2]["approval"], "missing")

    def test_show_prints_path_facts_body_tasks_and_approval(self):
        out = self.tree_cli("show", "feature:fast")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("path: %s" % self.fast_path, out.stdout)
        self.assertIn(
            "status=active targets=design:state-system approval=approved "
            "approved_at=2026-12-06T10:00:00+00:00 approved_by=-",
            out.stdout,
        )
        self.assertIn("Do the thing.", out.stdout)
        self.assertIn("--- tasks ---", out.stdout)
        self.assertIn("task:wire [blocked] Wire it  <- task:build", out.stdout)
        self.assertIn("task:build [todo] Build it  <- -", out.stdout)
        self.assertIn("path: %s" % self.wire_path, out.stdout)
        self.assertIn("path: %s" % self.build_path, out.stdout)

    def test_show_takes_a_bare_slug(self):
        out = self.tree_cli("show", "fast")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("path: %s" % self.fast_path, out.stdout)
        self.assertIn("Do the thing.", out.stdout)

    def test_status_reports_a_task_blocked_by_a_non_terminal_task(self):
        out = self.tree_cli("status", "fast")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("feature:fast Fast path", out.stdout)
        self.assertIn("status=active", out.stdout)
        self.assertIn("targets=design:state-system", out.stdout)
        self.assertIn("approval=approved", out.stdout)
        self.assertIn("approved_at=2026-12-06T10:00:00+00:00", out.stdout)
        self.assertIn("approved_by=-", out.stdout)
        self.assertIn("tasks: open=2 ready=1 blocked=1", out.stdout)
        self.assertIn("task:wire [blocked] Wire it blocked_by=task:build", out.stdout)
        self.assertIn("task:build [todo] Build it blocked_by=-", out.stdout)

    def test_next_refuses_a_feature_with_no_approval_and_leaves_it_byte_identical(self):
        before = self.fixture_bytes()
        out = self.tree_cli("next", "unapproved")
        self.assertEqual(out.returncode, 1)
        self.assertEqual(
            out.stderr.strip(),
            "feature:unapproved is not approved; ask the human, then run "
            "'sdlc approve unapproved'",
        )
        self.assertEqual(self.fixture_bytes(), before)

    def test_next_returns_the_todo_task_and_skips_a_blocked_one(self):
        out = self.tree_cli("next", "fast")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(
            out.stdout.strip(),
            "task:build [todo] Build it  (feature feature:fast)",
        )

    def test_next_without_a_key_skips_a_done_feature(self):
        self.write_feature("aaa-done", "Done feature", status="done")
        self.write_task("aaa-done", "01-open", "done-open", "Done open", "todo")
        out = self.tree_cli("next")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(
            out.stdout.strip(),
            "task:alpha-build [todo] Alpha build  (feature feature:alpha)",
        )

    def test_next_without_a_key_takes_the_first_approved_feature_by_id(self):
        out = self.tree_cli("next")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(
            out.stdout.strip(),
            "task:alpha-build [todo] Alpha build  (feature feature:alpha)",
        )

    def test_an_unknown_key_raises_cli_error(self):
        with self.assertRaises(sdlc_issues.CliError) as caught:
            sdlc_issues.resolve_tree_feature("feature:nope", self.tree)
        self.assertIn("no feature", str(caught.exception))

    def test_the_tree_path_never_calls_gh(self):
        def no_gh(*args, **kwargs):
            raise AssertionError("gh was called: %r" % (args,))

        class NoGh:
            def __getattr__(self, name):
                raise AssertionError("gh was called: %s" % name)

        commands = (
            ("list",),
            ("show", "fast"),
            ("status", "fast"),
            ("next", "fast"),
        )
        with mock.patch.dict(
            os.environ, {"AI_SDLC_STATE": self.tree, "SDLC_REPO": ""}, clear=False
        ):
            for argv in commands:
                with self.subTest(command=argv[0]):
                    output = io.StringIO()
                    with mock.patch.object(sdlc_issues, "gh", no_gh), \
                            mock.patch.object(sdlc_issues, "GH", NoGh()), \
                            mock.patch("sys.stdout", output):
                        code = sdlc_issues.main(list(argv))
                    self.assertEqual(code, 0, output.getvalue())
