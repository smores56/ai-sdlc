#!/usr/bin/env python3
"""Stateless sdlc CLI: GitHub Issues are the system of record.

Feature = issue labeled type:feature; tasks = sub-issues with blocked-by
links; approval = the status:approved label plus a comment holding the
canonical design hash.
"""

import argparse
import datetime
import hashlib
import json
import os
import re
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
from collections import namedtuple

import flow

DEFAULT_REGISTRY_DIR = "registry"
PAGE_SIZE = 100
HASH_RE = re.compile(r"(?m)^[ \t]*Approved design sha256:([0-9a-f]{64})[ \t]*$")
# The approval comment is exactly these one or two lines: review text may quote
# an approval, so a substring match must not re-point the approved hashes.
APPROVAL_RE = re.compile(
    r"^[ \t]*Approved design sha256:([0-9a-f]{64})[ \t]*"
    r"(?:\n[ \t]*Approved criteria sha256:([0-9a-f]{64})[ \t]*)?$"
)
TERMINAL = ("done", "canceled")

# A ranking block is fenced YAML named `ranking`; comments backfill it when a
# body cannot be rewritten. The parser below is deliberately a subset: the
# project has no YAML dependency and the block is a flat map.
RANKING_FENCE_RE = re.compile(
    r"(?m)^(?P<indent>[ \t]*)(?P<fence>`{3,}|~{3,})[ \t]*"
    r"(?P<info>(?:yaml[ \t]+ranking|ranking[ \t]+yaml|ranking))[ \t]*$",
    re.IGNORECASE,
)
RANKING_THEMES = ("tooling", "system", "site")
RANKING_TIMINGS = ("any", "window", "human", "seasonal")
RANKING_EFFORTS = ("S", "M", "L")
RANKING_DEFAULTS = {
    "impact": 3,
    "risk": 3,
    "effort": "M",
    "theme": "system",
    "timing": "any",
    "unblocks": (),
    "after": (),
    "hold": False,
}
# Scheduled work comes before work that can fill any slot; seasonal is last.
RANKING_LANES = {"window": 0, "human": 1, "any": 2, "seasonal": 3}
EFFORT_WEIGHT = {"S": 1.0, "M": 1.8, "L": 3.0}

# Acceptance criteria are a machine-readable checklist: goal mode reads the
# section, so a section with prose or unchecked boxes must not look valid.
ACCEPTANCE_HEADER_RE = re.compile(
    r"(?ims)^##[ \t]+Acceptance[ \t]+criteria[ \t]*\n(.*?)(?=^## |\Z)"
)
CHECKLIST_RE = re.compile(
    r"^[ \t]*[-*][ \t]+\[(?P<mark>[ xX])\][ \t]+(?P<text>\S.*?)[ \t]*$"
)
PLACEHOLDER_RE = re.compile(
    r"^(?:tbd|tba|tbc|todo|to do|pending|placeholder|n/?a|none|"
    r"to be (?:determined|decided)|\.{3,}|<[^>]*>|\{[^}]*\})$",
    re.IGNORECASE,
)
VAGUE_RE = re.compile(
    r"\b(?:better|robust|improv(?:e|ed|es|ing|ement)|reasonable|as needed|"
    r"appropriate|proper|properly)\b",
    re.IGNORECASE,
)
# Vague words inside code, URLs, or paths are not prose: mask those before the
# scan so `/etc/improve` and `clean_env()` never trip the vocabulary.
FENCED_CODE_RE = re.compile(
    r"(?ms)^[ \t]*(?:`{3,}|~{3,})[^\n]*\n.*?^[ \t]*(?:`{3,}|~{3,})[ \t]*$"
)
INLINE_CODE_RE = re.compile(r"(`+)(?:(?!\1).)*?\1", re.DOTALL)
URL_RE = re.compile(r"\b(?:https?://|www\.)\S+", re.IGNORECASE)
PATH_RE = re.compile(r"(?<!\S)(?:[A-Za-z0-9_.~+-]*/)+[A-Za-z0-9_.~+-]+(?!\S)")
# An explicit observation clause: everything after it is what the reader runs.
VERIFY_RE = re.compile(r"\s*(?:—|–|--?)\s*Verify:\s*(.*)\Z", re.IGNORECASE | re.DOTALL)
SOURCE_EXT_RE = re.compile(
    r"\b[\w.-]+\.(?:py|js|mjs|cjs|ts|tsx|jsx|go|rs|lua|sh|bash|bats|c|h|cc|"
    r"cpp|cxx|hpp|java|rb|php|cs|kt|kts|swift|nix|pl|pm|ex|exs|hs|scala|"
    r"clj|dart|r)\b",
    re.IGNORECASE,
)
# Any one of these is a way for a reader to observe the claim. The list is the
# design's anchor set and deliberately stops there; a bare assertion is not one.
ANCHOR_RES = (
    INLINE_CODE_RE,
    URL_RE,
    re.compile(r"#\d+"),
    PATH_RE,
    re.compile(r"(?<!\S)--?[A-Za-z][\w-]*"),
    re.compile(r"\b\d+(?:\.\d+)?\b"),
    re.compile(r"(?:^|(?<=\s))(?:\"[^\"]+\"|'[^']+')(?=$|[\s.,;:!?)])"),
    re.compile(r"\[[^\]]+\]|[<{][^>}]+[>}]"),
    SOURCE_EXT_RE,
    re.compile(r"\b[a-z][a-z0-9]*(?:_[a-z0-9]+)+\b"),
    re.compile(r"\b[A-Za-z][A-Za-z0-9]*(?:-[A-Za-z0-9]+)+\b"),
    re.compile(r"\b[A-Za-z][\w.-]*:[A-Za-z0-9][\w.-]*"),
)
# A legacy feature states its contract as prose before the checklist existed.
# The mirror rule copies those clauses verbatim; it never rewrites intent.
LEGACY_ACCEPTANCE_RE = re.compile(
    r"(?ims)^[ \t]*Acceptance:[ \t]*(?P<text>.*?)(?=\n[ \t]*\n|\Z)"
)
LEGACY_VERIFY_RE = re.compile(
    r"(?ims)^[ \t]*(?:Tests?|Verify):[ \t]*(?P<text>.*?)(?=\n[ \t]*\n|\Z)"
)
PLAN_HEADER_RE = re.compile(r"(?m)^## Plan[ \t]*$")

FEATURE_FIELDS = "number,title,body,state,labels,comments,subIssues,url"
TASK_FIELDS = "number,title,state,labels,blockedBy"
NODE_FIELDS = "number,title,state,labels"

FEATURE_GRAPH_QUERY = """
query($owner: String!, $name: String!, $number: Int!) {
  repository(owner: $owner, name: $name) {
    issue(number: $number) {
      number title body state url
      labels(first: 50) { nodes { name } }
      comments(last: 100) { nodes { author { login } body createdAt } }
      subIssues(first: 100) {
        nodes {
          number title state
          labels(first: 50) { nodes { name } }
          blockedBy(first: 50) { nodes { number state title } }
        }
      }
    }
  }
}
"""

REVDIFF_NOTE_RE = re.compile(
    r"^## (?P<file>.+?):(?P<start>\d+)(?:-(?P<end>\d+))? \((?P<type>\+|-| )\)$"
)
REVDIFF_FILE_RE = re.compile(r"^## (?P<file>.+) \(file-level\)$")
REVIEW_MARKER_RE = re.compile(r"<!-- sdlc-review:n\d+:[0-9a-f]{12} -->")

Approval = namedtuple(
    "Approval", "state design approved comment reason criteria approved_criteria"
)
Acceptance = namedtuple("Acceptance", "checked text")
AcceptanceProblem = namedtuple("AcceptanceProblem", "code level detail refusal")
Mirror = namedtuple("Mirror", "source items problems section")
Finding = namedtuple("Finding", "code level message path")
ReviewNote = namedtuple("ReviewNote", "file start end text")
Ranking = namedtuple(
    "Ranking", "impact risk effort theme timing unblocks after hold source"
)
RankRow = namedtuple("RankRow", "feature ranking score reason")
TuiMode = namedtuple("TuiMode", "view feature")
# Seconds between mtime scans of the state checkout. Small enough that an edit
# lands on the next redraw, large enough that a tick is a handful of stats.
TUI_WATCH_INTERVAL = 1.0
TUI_SOCKET_NAME = "fzf.sock"
TUI_FZF_FLAGS = (
    "--layout=default", "--border", "--info=inline",
    "--id-nth=1", "--track", "--prompt", "sdlc> ",
    "--preview-window", "up:60%,border-bottom,wrap",
)


class CliError(Exception):
    pass


_CONTROL = re.compile(
    r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f"
    r"\u200b-\u200f\u202a-\u202e\u2066-\u2069\ufeff]"
)


def clean(value):
    """Strip control characters: issue text is untrusted and reaches the terminal."""
    return _CONTROL.sub("", value) if isinstance(value, str) else value


def one_line(value):
    return clean(value).replace("\t", " ").replace("\r", " ").replace("\n", " ")


def gh(*args, input=None):
    try:
        proc = subprocess.run(["gh", *args], capture_output=True, text=True, input=input)
    except FileNotFoundError:
        raise CliError("gh not found on PATH")
    if proc.returncode != 0:
        detail = proc.stderr.strip() or proc.stdout.strip() or "exit %d" % proc.returncode
        raise CliError("gh %s failed: %s" % (" ".join(args[:2]), detail))
    return proc.stdout


def gh_json(*args, input=None, error=None):
    out = gh(*args, input=input)
    try:
        return json.loads(out)
    except ValueError:
        raise CliError(error or "gh %s returned invalid JSON" % " ".join(args[:2]))


def fetch_issue(repo, number, fields=FEATURE_FIELDS):
    return GH.view_issue(repo, number, fields)


def split_repo(repo, what="registry repo"):
    if "/" not in repo:
        raise CliError("%s must be owner/name, got %r" % (what, repo))
    return repo.split("/", 1)


class GhTransport:
    name = "gh"

    def list_issues(self, repo, state="open", limit=500):
        return gh_json(
            "issue", "list", "--repo", repo,
            "--state", state,
            "--json", FEATURE_FIELDS, "--limit", str(limit),
        )

    def view_issue(self, repo, number, fields=FEATURE_FIELDS):
        return gh_json("issue", "view", str(number), "--repo", repo, "--json", fields)

    def feature_graph(self, repo, number):
        owner, name = split_repo(repo)
        payload = gh_json(
            "api", "graphql",
            "-F", "owner=%s" % owner,
            "-F", "name=%s" % name,
            "-F", "number=%d" % int(number),
            "-f", "query=%s" % FEATURE_GRAPH_QUERY,
            error="gh api graphql returned an unexpected payload",
        )
        return feature_graph_issue(payload, repo, number)

    def edit_labels(self, repo, number, add=(), remove=()):
        if not add and not remove:
            return
        command = ["issue", "edit", str(number), "--repo", repo]
        for name in add:
            command += ["--add-label", name]
        for name in remove:
            command += ["--remove-label", name]
        gh(*command)

    def edit_task(self, repo, number, title=None, add_blocked_by=(), remove_blocked_by=()):
        if title is None and not add_blocked_by and not remove_blocked_by:
            return
        command = ["issue", "edit", str(number), "--repo", repo]
        if title is not None:
            command += ["--title", title]
        for blocker in add_blocked_by:
            command += ["--add-blocked-by", str(blocker)]
        for blocker in remove_blocked_by:
            command += ["--remove-blocked-by", str(blocker)]
        gh(*command)

    def close_issue(self, repo, number):
        gh("issue", "close", str(number), "--repo", repo)

    def create_issue(self, repo, title, body, labels=(), parent=None, blocked_by=()):
        command = ["issue", "create", "--repo", repo, "--title", title, "--body", body]
        for label in labels:
            command += ["--label", label]
        if parent is not None:
            command += ["--parent", str(parent)]
        if blocked_by:
            command += ["--blocked-by", ",".join(str(number) for number in blocked_by)]
        return gh(*command)

    def comment(self, repo, number, body=None, editor=False, body_file=False):
        command = ["issue", "comment", str(number), "--repo", repo]
        if editor:
            return gh(*command, "--editor")
        if body_file:
            # Review notes can outgrow argv.
            return gh(*command, "--body-file", "-", input=body)
        return gh(*command, "--body", body)




GH = GhTransport()


def repo_path(repo, suffix=""):
    owner, name = split_repo(repo)
    return "/repos/%s/%s%s" % (path_quote(owner), path_quote(name), suffix)


def rest_issue(data):
    """Project a REST issue onto gh's `--json` shape."""
    return {
        "number": int(data["number"]),
        "title": data.get("title") or "",
        "body": data.get("body") or "",
        "state": (data.get("state") or "").upper(),
        "labels": [
            {"name": entry.get("name")}
            for entry in data.get("labels") or []
            if entry.get("name")
        ],
        "url": data.get("html_url") or "",
    }


def http_error_detail(exc):
    raw = exc.read().decode("utf-8", "replace").strip()
    try:
        message = json.loads(raw).get("message")
    except (ValueError, AttributeError):
        message = None
    return message or raw[:500] or "HTTP %d" % exc.code


def editor_command():
    return shlex.split(
        os.environ.get("GIT_EDITOR")
        or os.environ.get("VISUAL")
        or os.environ.get("EDITOR")
        or "vi"
    )


def open_editor(path):
    editor = editor_command()
    try:
        proc = subprocess.run(editor + [path])
    except FileNotFoundError:
        raise CliError("editor not found on PATH: %s" % " ".join(editor))
    if proc.returncode != 0:
        raise CliError("editor exited %d" % proc.returncode)


def edit_message():
    with tempfile.TemporaryDirectory(prefix="sdlc-comment-") as tmp:
        path = os.path.join(tmp, "comment.md")
        with open(path, "w"):
            pass
        open_editor(path)
        with open(path) as fh:
            return fh.read().rstrip()


def normalize_feature_issue(issue):
    issue["body"] = issue.get("body") or ""
    issue["labels"] = node_list(issue.get("labels"))
    issue["comments"] = node_list(issue.get("comments"))
    tasks = node_list(issue.get("subIssues"))
    for task in tasks:
        task["labels"] = node_list(task.get("labels"))
    issue["subIssues"] = {"nodes": tasks, "totalCount": len(tasks)}
    return issue


def feature_graph_issue(payload, repo, number):
    try:
        issue = payload["data"]["repository"]["issue"]
    except (KeyError, TypeError):
        raise CliError("gh api graphql returned an unexpected payload")
    if not issue:
        raise CliError("issue #%s not found in %s" % (number, repo))
    return normalize_feature_issue(issue)


def registry_repo():
    repo = os.environ.get("SDLC_REPO")
    if not repo:
        raise CliError("SDLC_REPO is not set; export it or pass --repo")
    return repo


def node_list(value):
    """Accept both GraphQL's {nodes,totalCount} and plain arrays."""
    if isinstance(value, dict):
        return value.get("nodes") or []
    return value or []


def labels_of(issue):
    return {entry.get("name") for entry in issue.get("labels") or [] if entry.get("name")}


def lifecycle_of(issue):
    labels = labels_of(issue)
    for status in ("done", "canceled", "in-progress", "todo"):
        if "status:%s" % status in labels:
            return status
    return None


def display_status(issue):
    return lifecycle_of(issue) or ("closed" if issue.get("state") == "CLOSED" else "open")


def repo_names(issue):
    names = sorted(name[len("repo:") :] for name in labels_of(issue) if name.startswith("repo:"))
    return ",".join(names)


DESIGN_HEADER_RE = re.compile(r"(?ms)^## Design[ \t]*\n(.*?)(?=^## |\Z)")


def design_section(body):
    """Canonical `## Design` content, or None.

    LF line endings, no trailing whitespace, no blank edges, no final
    newline: edits that keep the meaning keep the hash.
    """
    if not body:
        return None
    text = body.replace("\r\n", "\n").replace("\r", "\n")
    match = DESIGN_HEADER_RE.search(text)
    if not match:
        return None
    lines = [line.rstrip() for line in match.group(1).split("\n")]
    while lines and not lines[0]:
        lines.pop(0)
    while lines and not lines[-1]:
        lines.pop()
    return "\n".join(lines)


def design_hash(body):
    section = design_section(body)
    if section is None:
        return None
    return hashlib.sha256(section.encode("utf-8")).hexdigest()


def acceptance_sections(body):
    """Every `## Acceptance criteria` section content; empty when absent."""
    if not body:
        return []
    text = body.replace("\r\n", "\n").replace("\r", "\n")
    return [match.group(1) for match in ACCEPTANCE_HEADER_RE.finditer(text)]


def acceptance_section(body):
    """The first `## Acceptance criteria` content, or None when absent."""
    sections = acceptance_sections(body)
    return sections[0] if sections else None


def criteria_hash(body):
    """sha256 of the checklist text with checkbox state normalized.

    Checking a box is progress, not a new contract, so `[x]` hashes as `[ ]`.
    The same canonicalization as the design hash keeps whitespace noise out.
    """
    sections = acceptance_sections(body)
    if not sections:
        return None
    lines = [line.rstrip() for line in sections[0].split("\n")]
    while lines and not lines[0]:
        lines.pop(0)
    while lines and not lines[-1]:
        lines.pop()
    normalized = "\n".join(lines)
    normalized = re.sub(r"(?m)^([ \t]*[-*][ \t]+)\[[xX]\]", r"\1[ ]", normalized)
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


TreeApproval = namedtuple("TreeApproval", "state approver")


def tree_root():
    """The state checkout tree-facing commands read: $AI_SDLC_STATE, else the cwd."""
    root = tui_state_root(None)
    if not root or not flow.is_state_tree(root):
        raise CliError("no state tree found; pass --repo for the GitHub path")
    return root


def find_tree_feature(root, key):
    """The feature node for `feature:<slug>` or a bare slug; ambiguity raises."""
    nodes, _ = flow.load(root)
    matches = [
        node for node in nodes.values()
        if node.kind == "feature" and (node.id == key or node.id == "feature:" + key)
    ]
    if len(matches) > 1:
        raise CliError(
            "feature %r is ambiguous in the state tree at %s: %s"
            % (key, root, ", ".join(sorted(node.id for node in matches)))
        )
    return matches[0] if matches else None


def resolve_tree_feature(key, root=None):
    """(root, feature) for a tree feature; a missing key raises."""
    root = tree_root() if root is None else root
    feature = find_tree_feature(root, key)
    if feature is None:
        raise CliError("no feature %r in the state tree at %s" % (key, root))
    return root, feature


def tree_approver(path):
    """`<author> <date>` of the last commit touching the file, or None."""
    if not path:
        return None
    output = flow.git(
        os.path.dirname(path), "log", "-1", "--format=%an %cs", "--",
        os.path.basename(path),
    )
    return output.strip() if output else None


def tree_approval_state(feature):
    """A well-formed approval table is the whole state; history is the who."""
    state = "approved" if flow.valid_approval(feature.data.get("approval")) else "missing"
    return TreeApproval(state, tree_approver(feature.path))


def tree_approval_at(feature):
    record = feature.data.get("approval")
    if not flow.valid_approval(record):
        return None
    return record["at"]


def tree_targets(feature):
    return [ref for ref in (feature.data.get("targets") or []) if isinstance(ref, str)]


def tree_task_record(task):
    """The dict `tui_state_task_status` reads for one task node."""
    return {
        "id": task.id,
        "title": task.data.get("title") or "",
        "status": task.data.get("status") or "",
        "blocked_by": [ref for ref in (task.data.get("blocked_by") or [])
                       if isinstance(ref, str)],
    }


def tree_task_index(nodes):
    return {node.id: tree_task_record(node)
            for node in nodes.values() if node.kind == "task"}


def tree_feature_tasks(feature, nodes):
    return sorted(
        (node for node in nodes.values()
         if node.kind == "task" and node.data.get("feature") == feature.id),
        key=lambda node: node.path,
    )


def tree_acceptance_errors(feature):
    """Blocking acceptance errors for the tree path.

    A tree feature states its plan as `## Tasks`; the criteria section is
    optional there, so its absence alone is not a refusal.
    """
    return [problem for problem in acceptance_problems(feature.body)
            if problem.level == "error" and problem.code != "acceptance-missing"]


def selected_repo(args):
    """The GitHub registry repo, or None when the state tree is the source.

    ``SDLC_REPO`` deliberately does not count: shells export it for unrelated
    scripts, and a resolving tree is the ledger. Only ``--repo`` asks for GitHub.
    """
    return args.repo or None


def acceptance_items(body):
    """Checklist items under the section, or None when the section is absent.

    An empty list means the section exists but holds no checklist item, which
    is distinct from a missing section.
    """
    section = acceptance_section(body)
    if section is None:
        return None
    items = []
    for line in section.splitlines():
        match = CHECKLIST_RE.match(line)
        if match:
            items.append(Acceptance(match.group("mark").lower() == "x", match.group("text").strip()))
    return items


def mask_vague(text):
    """Blank code, URLs, and paths so their contents cannot trip the vague scan."""
    text = FENCED_CODE_RE.sub(" ", text)
    text = INLINE_CODE_RE.sub(" ", text)
    text = URL_RE.sub(" ", text)
    return PATH_RE.sub(" ", text)


def has_anchor(text):
    """True when the text names one of the design's observation anchors."""
    return any(pattern.search(text) for pattern in ANCHOR_RES)


def observable(text):
    """True when the claim or its `— Verify:` clause names an anchor.

    The Verify clause is a way to state the observation, not a waiver: its
    contents must name a command, test, path, issue, or other anchor too.
    """
    match = VERIFY_RE.search(text)
    if match:
        claim = text[: match.start()]
        return has_anchor(claim) or has_anchor(match.group(1))
    return has_anchor(text)


def criterion_problem(text):
    """(code, detail) for an empty, placeholder, vague, or unobservable item."""
    text = (text or "").strip()
    if not text:
        return ("empty", "is empty")
    if PLACEHOLDER_RE.match(text):
        return ("placeholder", "is a placeholder: %r" % one_line(text))
    match = VAGUE_RE.search(mask_vague(text))
    if match:
        return ("vague", "contains vague word %r: %r" % (match.group(0), one_line(text)))
    if not observable(text):
        return (
            "unobservable",
            "is not observable (no command, path, symbol, URL, issue, number, "
            "or literal): %r" % one_line(text),
        )
    return None


def acceptance_problems(body):
    """Every structural and per-item problem, in design order.

    `detail` is the `check --features` wording; `refusal` is the fragment the
    per-command refusal lines use after the issue number.
    """
    sections = acceptance_sections(body)
    if not sections:
        detail = "no '## Acceptance criteria' section"
        return [AcceptanceProblem("acceptance-missing", "error", detail, "has " + detail)]
    if len(sections) > 1:
        detail = "more than one '## Acceptance criteria' section"
        return [AcceptanceProblem("acceptance-duplicate", "error", detail, "has " + detail)]
    section = sections[0]
    items = []
    nonitems = []
    for number, line in enumerate(section.splitlines(), start=1):
        if not line.strip():
            continue
        match = CHECKLIST_RE.match(line)
        if match:
            items.append(Acceptance(match.group("mark").lower() == "x", match.group("text").strip()))
        else:
            nonitems.append((number, line.strip()))
    if not items and not nonitems:
        return [
            AcceptanceProblem(
                "acceptance-empty",
                "error",
                "'## Acceptance criteria' has no checklist items",
                "has no acceptance criteria items",
            )
        ]
    problems = []
    for number, line in nonitems:
        shown = one_line(line)
        problems.append(
            AcceptanceProblem(
                "acceptance-nonitem",
                "error",
                "non-checklist line %d: %r" % (number, shown),
                "'## Acceptance criteria' contains a non-checklist line %d: %r"
                % (number, shown),
            )
        )
    compound = []
    for index, item in enumerate(items, start=1):
        problem = criterion_problem(item.text)
        if problem:
            code, detail = problem
            problems.append(
                AcceptanceProblem(
                    "acceptance-%s" % code,
                    "error",
                    "item %d %s" % (index, detail),
                    "criterion %d %s" % (index, detail),
                )
            )
        if ";" in item.text:
            compound.append(
                AcceptanceProblem(
                    "acceptance-compound",
                    "warning",
                    "item %d joins multiple claims with ';'" % index,
                    "criterion %d joins multiple claims with ';'" % index,
                )
            )
    return problems + compound


def _paragraph_text(match):
    """A legacy paragraph with line wraps collapsed and wording intact."""
    return " ".join(
        part.strip() for part in match.group("text").splitlines() if part.strip()
    )


def _split_clauses(text):
    """Split a legacy paragraph on `;`; every clause is copied, none dropped."""
    return [clause.strip() for clause in text.split(";")]


def legacy_criteria_source(body):
    """(description, clauses) of the first legacy acceptance source.

    Priority: an existing criteria section, an `Acceptance:` paragraph, then an
    explicit `Tests:`/`Verify:` sentence. `(None, None)` means the body names no
    source; the clause text is never paraphrased.
    """
    items = acceptance_items(body)
    if items is not None:
        return "`## Acceptance criteria` section", [item.text for item in items]
    if not body:
        return None, None
    match = LEGACY_ACCEPTANCE_RE.search(body)
    if match:
        return "`Acceptance:` paragraph", _split_clauses(_paragraph_text(match))
    match = LEGACY_VERIFY_RE.search(body)
    if match:
        return "`Tests:`/`Verify:` sentence", _split_clauses(_paragraph_text(match))
    return None, None


def _verification_token(body, source):
    """The token the body already names in a Tests:/Verify: sentence, else None."""
    if source == "`Tests:`/`Verify:` sentence":
        return None
    match = LEGACY_VERIFY_RE.search(body or "")
    return _paragraph_text(match) if match else None


def mirror_criteria(body):
    """Derive the `## Acceptance criteria` section a legacy body already states.

    The rule T3 applies: copy each clause verbatim, split on `;`, never check a
    box, and carry an existing Tests:/Verify: token into a `— Verify:` clause.
    A structural, placeholder, vague, or unobservable clause refuses: `section`
    is None and `problems` holds the `acceptance-*` codes. This derives the text
    only; `replace_criteria` splices it without touching the design or plan.
    """
    source, clauses = legacy_criteria_source(body)
    if source is None:
        problem = AcceptanceProblem(
            "acceptance-missing",
            "error",
            "no legacy acceptance source",
            "has no legacy acceptance source",
        )
        return Mirror(None, [], [problem], None)
    if not clauses:
        problem = AcceptanceProblem(
            "acceptance-empty",
            "error",
            "'## Acceptance criteria' has no checklist items",
            "has no acceptance criteria items",
        )
        return Mirror(source, [], [problem], None)
    verify = _verification_token(body, source)
    items = []
    problems = []
    for index, clause in enumerate(clauses, start=1):
        text = clause
        if verify and text and not VERIFY_RE.search(text):
            text = "%s — Verify: %s" % (text, verify)
        items.append(text)
        problem = criterion_problem(text)
        if problem:
            code, detail = problem
            problems.append(
                AcceptanceProblem(
                    "acceptance-%s" % code,
                    "error",
                    "criterion %d %s" % (index, detail),
                    "criterion %d %s" % (index, detail),
                )
            )
    section = None
    if not problems:
        section = "## Acceptance criteria\n\n" + "".join(
            "- [ ] %s\n" % text for text in items
        )
    return Mirror(source, items, problems, section)


def replace_criteria(body, section):
    """Return `body` with `section` replacing the criteria block or following Plan.

    Only the criteria section changes: everything before its header, including
    `## Design` and `## Plan`, is preserved byte for byte.
    """
    body = body or ""
    block = section.rstrip("\n") + "\n"
    match = ACCEPTANCE_HEADER_RE.search(body)
    if match:
        before = body[: match.start()]
        after = body[match.end():]
        if after and not after.startswith("\n"):
            block += "\n"
        return before + block + after
    start = len(body)
    plan = PLAN_HEADER_RE.search(body)
    if plan:
        following = re.search(r"(?m)^## ", body[plan.end():])
        if following:
            start = plan.end() + following.start()
    before = body[:start]
    after = body[start:]
    if not before or before.endswith("\n\n"):
        prefix = ""
    elif before.endswith("\n"):
        prefix = "\n"
    else:
        prefix = "\n\n"
    suffix = "" if not after or after.startswith("\n") else "\n"
    return before + prefix + block + suffix + after


def acceptance_findings(issue):
    """Every acceptance problem in one feature issue as a Finding."""
    path = "#%d" % issue["number"]
    findings = [
        Finding(problem.code, problem.level, problem.detail, path)
        for problem in acceptance_problems(issue.get("body"))
    ]
    items = acceptance_items(issue.get("body"))
    if items is not None:
        unchecked = sum(not item.checked for item in items)
        if unchecked and lifecycle_of(issue) == "done":
            findings.append(
                Finding(
                    "acceptance-unchecked",
                    "error",
                    "%d of %d criteria unchecked on a done feature" % (unchecked, len(items)),
                    path,
                )
            )
    approved, approved_criteria, _ = approval_comment(issue)
    if approved is not None and approved_criteria is None:
        findings.append(
            Finding("acceptance-unsealed", "warning", "approval has no criteria hash (legacy)", path)
        )
    return findings


def open_acceptance_issues(repo):
    """Open features the acceptance gate owns; a canceled issue is not one."""
    issues = GH.list_issues(repo, state="open", limit=500)
    return [
        issue
        for issue in issues
        if "type:feature" in labels_of(issue) and lifecycle_of(issue) != "canceled"
    ]


def approval_comment(issue):
    """(design, criteria, comment) for the exact approval block, else (None, None, None).

    A legacy approval carries only the design line; its criteria is None, which
    is the `unsealed` state.
    """
    for comment in reversed(issue.get("comments") or []):
        body = (comment.get("body") or "").strip()
        match = APPROVAL_RE.fullmatch(body)
        if match:
            return match.group(1), match.group(2), comment
    return None, None, None


def approval_state(issue):
    """needs-reapproval beats approved; a missing hash is not approval."""
    current = design_hash(issue.get("body"))
    current_criteria = criteria_hash(issue.get("body"))
    approved, approved_criteria, comment = approval_comment(issue)
    labels = labels_of(issue)
    if current is None:
        return Approval(
            "missing", current, approved, comment, "no '## Design' section",
            current_criteria, approved_criteria,
        )
    if "status:needs-reapproval" in labels:
        return Approval(
            "stale", current, approved, comment, "status:needs-reapproval",
            current_criteria, approved_criteria,
        )
    if "status:approved" not in labels:
        return Approval(
            "missing", current, approved, comment, "no status:approved label",
            current_criteria, approved_criteria,
        )
    if approved is None:
        return Approval(
            "missing", current, approved, comment, "approved without a sha256 comment",
            current_criteria, approved_criteria,
        )
    if approved != current:
        return Approval(
            "stale", current, approved, comment, "design changed since approval",
            current_criteria, approved_criteria,
        )
    if approved_criteria is None:
        return Approval(
            "unsealed", current, approved, comment, "approval has no criteria hash (legacy)",
            current_criteria, approved_criteria,
        )
    if current_criteria is None or approved_criteria != current_criteria:
        return Approval(
            "stale", current, approved, comment, "criteria changed since approval",
            current_criteria, approved_criteria,
        )
    return Approval(
        "approved", current, approved, comment, "", current_criteria, approved_criteria
    )


def comment_author(comment):
    if not comment:
        return "-"
    return (comment.get("author") or {}).get("login") or "-"


def comment_date(comment):
    if not comment:
        return "-"
    return comment.get("createdAt") or "-"


def feature_issues(repo, all_states=False):
    issues = GH.list_issues(
        repo, state="all" if all_states else "open", limit=500
    )
    features = []
    for issue in issues:
        if "type:feature" not in labels_of(issue):
            continue
        # Label writes can lag the index ~15s; decide client-side instead of
        # trusting a server-side --label filter.
        if not all_states and (
            issue.get("state") == "CLOSED" or lifecycle_of(issue) in TERMINAL
        ):
            continue
        features.append(issue)
    return features


def _ranking_block(text, start_only=False):
    """The body of a `yaml ranking` fence, or None when there is no such block."""
    if not text:
        return None
    if start_only:
        stripped = text.lstrip()
        offset = len(text) - len(stripped)
        match = RANKING_FENCE_RE.match(stripped)
    else:
        offset = 0
        match = RANKING_FENCE_RE.search(text)
    if match is None:
        return None
    fence = match.group("fence")
    closing = re.compile(
        r"[ \t]*%s{%d,}[ \t]*$" % (re.escape(fence[0]), len(fence)), re.M
    )
    start = match.end() + offset
    end = closing.search(text, start)
    if end is None:
        return None
    return text[start : end.start()]


def _ranking_values(content):
    """Parse the flat YAML subset the ranking block permits."""
    data = {}
    key = None
    for raw in content.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("- ") and key is not None:
            data.setdefault(key, []).append(line[2:].strip())
            continue
        name, separator, value = line.partition(":")
        if not separator:
            continue
        key = name.strip().lower()
        data[key] = value.strip() if value.strip() else []
    return data


def _ranking_int(value, low, high, default):
    if isinstance(value, list):
        return default
    try:
        number = int(str(value).strip())
    except (TypeError, ValueError):
        return default
    return number if low <= number <= high else default


def _ranking_choice(value, choices, default):
    if isinstance(value, list):
        return default
    choice = str(value).strip().lower()
    return choice if choice in choices else default


def _ranking_effort(value, default):
    if isinstance(value, list):
        return default
    choice = str(value).strip().upper()
    return choice if choice in RANKING_EFFORTS else default


def _ranking_bool(value, default):
    if isinstance(value, list):
        return default
    text = str(value).strip().lower()
    if text in ("true", "yes", "1"):
        return True
    if text in ("false", "no", "0"):
        return False
    return default


def _ranking_numbers(value):
    if isinstance(value, list):
        items = value
    elif isinstance(value, str) and value.startswith("[") and value.endswith("]"):
        items = value[1:-1].split(",") if value[1:-1].strip() else []
    else:
        return ()
    numbers = []
    for item in items:
        try:
            number = int(str(item).strip())
        except (TypeError, ValueError):
            continue
        if number > 0:
            numbers.append(number)
    return tuple(numbers)


def _ranking_from_block(content, source):
    data = _ranking_values(content)
    return Ranking(
        _ranking_int(data.get("impact"), 1, 5, RANKING_DEFAULTS["impact"]),
        _ranking_int(data.get("risk"), 1, 5, RANKING_DEFAULTS["risk"]),
        _ranking_effort(data.get("effort"), RANKING_DEFAULTS["effort"]),
        _ranking_choice(data.get("theme"), RANKING_THEMES, RANKING_DEFAULTS["theme"]),
        _ranking_choice(data.get("timing"), RANKING_TIMINGS, RANKING_DEFAULTS["timing"]),
        _ranking_numbers(data.get("unblocks")),
        _ranking_numbers(data.get("after")),
        _ranking_bool(data.get("hold"), RANKING_DEFAULTS["hold"]),
        source,
    )


def ranking_of(issue):
    """Read metadata from the body, else the latest comment that starts with one."""
    content = _ranking_block(issue.get("body") or "")
    if content is not None:
        return _ranking_from_block(content, "body")
    for comment in reversed(node_list(issue.get("comments"))):
        content = _ranking_block(comment.get("body") or "", start_only=True)
        if content is not None:
            return _ranking_from_block(content, "comment")
    return Ranking(
        RANKING_DEFAULTS["impact"],
        RANKING_DEFAULTS["risk"],
        RANKING_DEFAULTS["effort"],
        RANKING_DEFAULTS["theme"],
        RANKING_DEFAULTS["timing"],
        RANKING_DEFAULTS["unblocks"],
        RANKING_DEFAULTS["after"],
        RANKING_DEFAULTS["hold"],
        None,
    )


def ranking_score(ranking):
    return (
        2 * ranking.impact + ranking.risk + 3 * len(ranking.unblocks)
    ) / EFFORT_WEIGHT[ranking.effort]


def ranking_reason(ranking):
    parts = []
    if ranking.hold:
        parts.append("hold")
    if ranking.unblocks:
        parts.append("blocks %d" % len(ranking.unblocks))
    parts.append(ranking.timing)
    return ", ".join(parts)


def rank_features(features, open_numbers):
    """The ready features in ranking order; a feature is ready when every
    `after` number is closed. Hold rows sort after every non-hold row."""
    rows = []
    for feature in features:
        ranking = ranking_of(feature)
        if any(number in open_numbers for number in ranking.after):
            continue
        rows.append(
            RankRow(feature, ranking, ranking_score(ranking), ranking_reason(ranking))
        )
    rows.sort(
        key=lambda row: (
            1 if row.ranking.hold else 0,
            0 if row.ranking.theme == "tooling" else 1,
            RANKING_LANES[row.ranking.timing],
            -row.score,
            1 if row.ranking.timing == "human" else 0,
            int(row.feature["number"]),
        )
    )
    return rows


def open_number_set(issues):
    return {
        int(issue["number"])
        for issue in issues
        if issue.get("state") == "OPEN" and lifecycle_of(issue) not in TERMINAL
    }


def resolve_number(repo, ref):
    if ref is None:
        raise CliError("a feature number or title is required")
    if str(ref).isdigit():
        return int(ref)
    needle = str(ref).lower()
    matches = [
        feature
        for feature in feature_issues(repo, all_states=True)
        if needle in (feature.get("title") or "").lower()
    ]
    if not matches:
        raise CliError("no feature matches %r" % ref)
    if len(matches) > 1:
        listing = ", ".join("#%d %s" % (feature["number"], feature["title"]) for feature in matches)
        raise CliError("%r is ambiguous: %s" % (ref, listing))
    return matches[0]["number"]


def resolve_feature(repo, ref):
    return fetch_issue(repo, resolve_number(repo, ref))


def open_blockers(task):
    return [node for node in node_list(task.get("blockedBy")) if node.get("state") == "OPEN"]


def blocker_path(repo, start, goal):
    """Issue numbers along blocked-by edges from `start` to `goal`, or None."""
    stack = [(start, [start])]
    seen = set()
    while stack:
        number, path = stack.pop()
        if number == goal:
            return path
        if number in seen:
            continue
        seen.add(number)
        for node in node_list(fetch_issue(repo, number, TASK_FIELDS).get("blockedBy")):
            stack.append((node["number"], path + [node["number"]]))
    return None


def task_state(task):
    if task.get("state") == "CLOSED":
        return "closed"
    if open_blockers(task):
        return "blocked"
    status = lifecycle_of(task)
    return "ready" if status == "todo" else status or "open"


def sub_tasks(repo, feature):
    nodes = node_list(feature.get("subIssues"))
    if all("blockedBy" in node for node in nodes):
        return nodes
    return [fetch_issue(repo, node["number"], TASK_FIELDS) for node in nodes]


def owning_feature(repo, number):
    """The feature whose sub-issues include `number`."""
    for feature in feature_issues(repo, all_states=True):
        for node in node_list(feature.get("subIssues")):
            if int(node["number"]) == int(number):
                return feature
    raise CliError(
        "#%d is not a task of any feature in %s; sdlc task edit takes a task"
        % (int(number), repo)
    )


def task_counts(tasks):
    open_count = ready = blocked = 0
    for task in tasks:
        state = task_state(task)
        open_count += task.get("state") != "CLOSED"
        ready += state == "ready"
        blocked += state == "blocked"
    return open_count, ready, blocked


def fzf(rows, header, preview=None, extra=()):
    """Pick one `value<TAB>label` row with fzf. Returns the value, or "".

    Only stdout is captured: fzf paints its interface on the terminal itself.
    An abort (130) is the user quitting; any other failure is surfaced so a
    rejected binding or an fzf without a required option is not a silent no-op.
    """
    if not shutil.which("fzf"):
        raise CliError("sdlc needs fzf on PATH")
    argv = ["fzf", "--delimiter", "\t", "--with-nth", "2..", "--header", header]
    if preview:
        argv += ["--preview", preview]
    argv += list(extra)
    proc = subprocess.run(
        argv,
        input="\n".join(rows) + "\n",
        stdout=subprocess.PIPE,
        text=True,
    )
    if proc.returncode == 130:
        return ""
    if proc.returncode != 0:
        raise CliError("fzf exited %d" % proc.returncode)
    if not proc.stdout.strip():
        return ""
    return proc.stdout.splitlines()[0].split("\t")[0]


def summary(feature):
    return (
        feature["number"],
        one_line(feature.get("title") or ""),
        display_status(feature),
        repo_names(feature),
    )


def path_row(issue):
    number, title, status, repo = summary(issue)
    return "\t".join([str(number), title, status, clean(repo or "-")])




def parse_revdiff_annotations(text):
    """Parse revdiff's `## file:line (type)` records into anchored notes."""
    notes = []
    current = None
    for raw in (text or "").split("\n"):
        note_match = REVDIFF_NOTE_RE.match(raw)
        file_match = None if note_match else REVDIFF_FILE_RE.match(raw)
        if note_match or file_match:
            parsed = note_match or file_match
            current = {
                "file": parsed.group("file"),
                "start": int(note_match.group("start")) if note_match else None,
                "end": int(note_match.group("end")) if note_match and note_match.group("end") else None,
                "lines": [],
            }
            notes.append(current)
        elif current is not None:
            # revdiff prefixes body lines that would look like a record header.
            escaped = raw.startswith(" ") and raw[1:].lstrip(" ").startswith("## ")
            current["lines"].append(raw[1:] if escaped else raw)
    for note in notes:
        lines = note["lines"]
        while lines and not lines[-1].strip():
            lines.pop()
        note["text"] = "\n".join(line.rstrip() for line in lines).strip()
    return [
        ReviewNote(note["file"], note["start"], note["end"], note["text"])
        for note in notes
    ]


def review_quote(note, body_lines, limit=20):
    """Quote the reviewed body lines; anchors are advisory, the quote is exact."""
    if not note.start:
        return None
    start = max(note.start, 1)
    end = min(note.end or start, len(body_lines))
    if start > end:
        return None
    picked = body_lines[start - 1 : end][:limit]
    quoted = "\n".join("> " + clean(line) for line in picked)
    if end - start + 1 > limit:
        quoted += "\n> …"
    return quoted


def review_marker(feature_number, note, body_lines=None):
    # Hash the quoted text, not the temp path: stable across line shifts, re-posted when the text changes.
    quote = review_quote(note, body_lines) if body_lines is not None else None
    digest = hashlib.sha256(
        ("%s\n%s" % (note.text.strip(), quote or "")).encode("utf-8")
    ).hexdigest()[:12]
    return "<!-- sdlc-review:n%d:%s -->" % (feature_number, digest)


def render_review(feature_number, title, body, notes, markers=()):
    body_lines = body.split("\n")
    kept = []
    seen = set(markers)
    for note in notes:
        marker = review_marker(feature_number, note, body_lines)
        if marker in seen:
            continue
        seen.add(marker)
        kept.append((note, marker))
    if not kept:
        return ""
    digest = design_hash(body)
    header = "## Review — #%d %s (design sha256:%s)" % (
        feature_number,
        one_line(title),
        digest[:12] if digest else "none",
    )
    blocks = []
    for note, marker in kept:
        if note.start and note.end and note.end != note.start:
            location = "lines %d–%d" % (note.start, note.end)
        elif note.start:
            location = "line %d" % note.start
        else:
            location = "file"
        block = [marker, "### %s" % location]
        quote = review_quote(note, body_lines)
        if quote:
            block += ["", quote]
        block += ["", clean(note.text)]
        blocks.append("\n".join(block))
    return "\n\n".join([header] + blocks) + "\n"




def confirm(prompt):
    sys.stderr.write("%s? [y/N] " % prompt)
    sys.stderr.flush()
    return sys.stdin.readline().strip().lower() in ("y", "yes")


def cmd_rank(args):
    repo = registry_repo()
    issues = GH.list_issues(repo, state="all", limit=500)
    features = [
        feature
        for feature in issues
        if "type:feature" in labels_of(feature)
        and feature.get("state") == "OPEN"
        and lifecycle_of(feature) not in TERMINAL
    ]
    if args.theme:
        features = [
            feature for feature in features if ranking_of(feature).theme == args.theme
        ]
    rows = rank_features(features, open_number_set(issues))
    if args.json:
        print(
            json.dumps(
                [
                    {
                        "number": row.feature["number"],
                        "title": one_line(row.feature.get("title") or ""),
                        "theme": row.ranking.theme,
                        "timing": row.ranking.timing,
                        "impact": row.ranking.impact,
                        "risk": row.ranking.risk,
                        "effort": row.ranking.effort,
                        "unblocks": list(row.ranking.unblocks),
                        "after": list(row.ranking.after),
                        "hold": row.ranking.hold,
                        "score": row.score,
                        "reason": row.reason,
                        "source": row.ranking.source,
                    }
                    for row in rows
                ],
                indent=2,
            )
        )
        return
    for row in rows:
        print(
            "#%d score=%.2f theme=%s timing=%s effort=%s reason=%s  %s"
            % (
                row.feature["number"],
                row.score,
                row.ranking.theme,
                row.ranking.timing,
                row.ranking.effort,
                row.reason,
                one_line(row.feature.get("title") or ""),
            )
        )


def cmd_list(args):
    repo = selected_repo(args)
    if repo is None:
        root = tree_root()
        nodes, _ = flow.load(root)
        features = sorted(
            (node for node in nodes.values() if node.kind == "feature"),
            key=lambda node: node.id,
        )
        if args.format == "path":
            for feature in features:
                print("\t".join([
                    feature.id,
                    one_line(feature.data.get("title") or ""),
                    feature.data.get("status") or "?",
                    clean(feature.path),
                ]))
            return
        if args.format == "json":
            rows = []
            for feature in features:
                rows.append({
                    "id": feature.id,
                    "number": None,
                    "url": None,
                    "title": feature.data.get("title") or "",
                    "status": feature.data.get("status") or "?",
                    "repo": None,
                    "state": None,
                    "approval": tree_approval_state(feature).state,
                })
            print(json.dumps(rows, indent=2))
            return
        for feature in features:
            status = feature.data.get("status") or "?"
            suffix = "+approved" if tree_approval_state(feature).state == "approved" else "+unapproved"
            print("%s [%s] %s" % (
                feature.id,
                status + suffix,
                one_line(feature.data.get("title") or ""),
            ))
        return
    features = feature_issues(repo, all_states=args.all)
    if args.format == "path":
        for feature in features:
            print(path_row(feature))
        return
    if args.format == "json":
        rows = []
        for feature in features:
            number, title, status, repo = summary(feature)
            rows.append(
                {
                    "id": str(number),
                    "number": number,
                    "title": title,
                    "status": status,
                    "repo": repo,
                    "state": feature.get("state"),
                    "approval": approval_state(feature).state,
                    "url": feature.get("url"),
                }
            )
        print(json.dumps(rows, indent=2))
        return
    for feature in features:
        labels = labels_of(feature)
        status = display_status(feature)
        if "status:needs-reapproval" in labels:
            status += "+needs-reapproval"
        elif "status:approved" in labels:
            status += "+approved"
        print(
            "#%d [%s] %s %s"
            % (
                feature["number"],
                status,
                repo_names(feature) or "-",
                one_line(feature.get("title") or ""),
            )
        )


def cmd_show(args):
    repo = selected_repo(args)
    if repo is None:
        root = tree_root()
        _, feature = resolve_tree_feature(args.feature, root)
        nodes, _ = flow.load(root)
        approval = tree_approval_state(feature)
        print("path: %s" % feature.path)
        print("status=%s targets=%s approval=%s approved_at=%s approved_by=%s" % (
            feature.data.get("status") or "?",
            ", ".join(tree_targets(feature)) or "-",
            approval.state,
            tree_approval_at(feature) or "-",
            approval.approver or "-",
        ))
        print(clean(feature.body))
        print("\n--- tasks ---")
        tasks_by_id = tree_task_index(nodes)
        tasks = tree_feature_tasks(feature, nodes)
        if not tasks:
            print("(no tasks)")
        for task in tasks:
            record = tree_task_record(task)
            print("%s [%s] %s  <- %s" % (
                task.id,
                tui_state_task_status(record, tasks_by_id),
                one_line(record["title"]),
                ", ".join(record["blocked_by"]) or "-",
            ))
            print("  path: %s" % task.path)
        return
    feature = resolve_feature(repo, args.feature)
    print(clean(feature.get("body") or ""))
    print("\n--- comments ---")
    comments = feature.get("comments") or []
    if not comments:
        print("(no comments)")
    for comment in comments:
        print(
            "\n[%s @ %s]\n%s"
            % (
                clean(comment_author(comment)),
                clean(comment_date(comment)),
                clean((comment.get("body") or "").strip()),
            )
        )


def status_lines(feature, tasks):
    approval = approval_state(feature)
    open_count, ready_count, blocked_count = task_counts(tasks)
    lines = [
        "#%d %s" % (feature["number"], one_line(feature.get("title") or "")),
        "state=%s labels=%s" % (
            feature.get("state"),
            one_line(",".join(sorted(labels_of(feature)))),
        ),
        "design_sha256=%s" % (approval.design or "-"),
        "approved_sha256=%s" % (approval.approved or "-"),
        "criteria_sha256=%s" % (approval.criteria or "-"),
        "approved_criteria_sha256=%s" % (approval.approved_criteria or "-"),
        "approved_by=%s" % clean(comment_author(approval.comment)),
        "approved_at=%s" % clean(comment_date(approval.comment)),
        "approval=%s" % approval.state,
    ]
    if approval.state == "stale":
        lines.append(
            "WARN: approval no longer matches; re-approval required (%s)"
            % clean(approval.reason)
        )
    elif approval.state == "unsealed":
        lines.append(
            "WARN: approval has no criteria hash (legacy); re-approval seals it (%s)"
            % clean(approval.reason)
        )
    elif approval.state == "missing":
        lines.append("WARN: no recorded approval (%s)" % clean(approval.reason))
    lines.append("tasks: open=%d ready=%d blocked=%d" % (open_count, ready_count, blocked_count))
    for task in tasks:
        blockers = open_blockers(task)
        suffix = " blocked_by=%s" % [node["number"] for node in blockers] if blockers else ""
        lines.append("  #%d [%s] %s%s" % (
            task["number"], task_state(task), one_line(task.get("title") or ""), suffix))
    return lines


def tree_status_lines(feature, tasks, tasks_by_id):
    approval = tree_approval_state(feature)
    statuses = [(task, tui_state_task_status(tree_task_record(task), tasks_by_id))
                for task in tasks]
    open_count = sum(1 for _, status in statuses if status not in TUI_STATE_TERMINAL)
    ready_count = sum(1 for _, status in statuses if status == "todo")
    blocked_count = sum(1 for _, status in statuses if status == "blocked")
    lines = [
        "%s %s" % (feature.id, one_line(feature.data.get("title") or "")),
        "status=%s" % (feature.data.get("status") or "?"),
        "targets=%s" % (", ".join(tree_targets(feature)) or "-"),
        "approval=%s" % approval.state,
        "approved_at=%s" % (tree_approval_at(feature) or "-"),
        "approved_by=%s" % (approval.approver or "-"),
        "tasks: open=%d ready=%d blocked=%d" % (open_count, ready_count, blocked_count),
    ]
    for task, status in statuses:
        record = tree_task_record(task)
        lines.append("  %s [%s] %s blocked_by=%s" % (
            task.id,
            status,
            one_line(record["title"]),
            ", ".join(record["blocked_by"]) or "-",
        ))
    return lines


def cmd_status(args):
    repo = selected_repo(args)
    if repo is None:
        root = tree_root()
        _, feature = resolve_tree_feature(args.feature, root)
        nodes, _ = flow.load(root)
        print("\n".join(tree_status_lines(
            feature, tree_feature_tasks(feature, nodes), tree_task_index(nodes))))
        return
    feature = GH.feature_graph(repo, resolve_number(repo, args.feature))
    tasks = sub_tasks(repo, feature)
    print("\n".join(status_lines(feature, tasks)))


def next_feature(repo, ref):
    if ref is not None:
        return resolve_feature(repo, ref)
    features = feature_issues(repo, all_states=False)
    if not features:
        raise CliError("no active features in %s" % repo)
    return fetch_issue(repo, features[0]["number"])


def next_number(repo, features):
    """First ranked feature when any metadata exists, else today's first feature."""
    if not any(ranking_of(feature).source for feature in features):
        return features[0]["number"]
    issues = GH.list_issues(repo, state="all", limit=500)
    rows = rank_features(features, open_number_set(issues))
    if not rows:
        raise CliError("no ready features in %s: every feature has an open after blocker" % repo)
    return rows[0].feature["number"]


def cmd_next(args):
    repo = selected_repo(args)
    if repo is None:
        root = tree_root()
        nodes, _ = flow.load(root)
        if args.feature is not None:
            _, feature = resolve_tree_feature(args.feature, root)
        else:
            features = sorted(
                (node for node in nodes.values()
                 if node.kind == "feature"
                 and node.data.get("status") in ("proposed", "active")),
                key=lambda node: node.id,
            )
            if not features:
                raise CliError("no features in the state tree at %s" % root)
            feature = features[0]
        approval = tree_approval_state(feature)
        if approval.state != "approved":
            raise CliError(
                "%s is not approved; ask the human, then run 'sdlc approve %s'"
                % (feature.id, feature.id.split(":", 1)[1])
            )
        problems = tree_acceptance_errors(feature)
        if problems:
            lines = ["%s has invalid acceptance criteria; refusing to start work" % feature.id]
            lines.extend(
                "  %s %s %s: %s" % (problem.level, problem.code, feature.id, problem.detail)
                for problem in problems
            )
            raise CliError("\n".join(lines))
        tasks_by_id = tree_task_index(nodes)
        tasks = tree_feature_tasks(feature, nodes)
        for task in tasks:
            record = tree_task_record(task)
            if tui_state_task_status(record, tasks_by_id) == "todo":
                print("%s [todo] %s  (feature %s)" % (
                    task.id, one_line(record["title"]), feature.id))
                return
        open_tasks = []
        for task in tasks:
            record = tree_task_record(task)
            status = tui_state_task_status(record, tasks_by_id)
            if status not in TUI_STATE_TERMINAL:
                open_tasks.append((task, record, status))
        blocked = [
            "  %s is blocked by %s" % (task.id, ", ".join(record["blocked_by"]))
            for task, record, status in open_tasks if status == "blocked"
        ]
        if blocked:
            raise CliError("no ready tasks for %s\n%s" % (feature.id, "\n".join(blocked)))
        if not open_tasks:
            raise CliError("no ready tasks for %s: no open tasks" % feature.id)
        raise CliError("no ready tasks for %s: no task is status:todo" % feature.id)
    if args.feature is not None:
        number = resolve_number(repo, args.feature)
    else:
        features = feature_issues(repo, all_states=False)
        if not features:
            raise CliError("no active features in %s" % repo)
        number = next_number(repo, features)
    feature = GH.feature_graph(repo, number)
    approval = approval_state(feature)
    if approval.state == "stale":
        raise CliError(
            "#%d approval is stale (now design sha256:%s, approved %s; %s); "
            "re-approval required: sdlc approve %d"
            % (
                feature["number"],
                (approval.design or "-")[:12],
                (approval.approved or "missing")[:12],
                approval.reason,
                feature["number"],
            )
        )
    if approval.state not in ("approved", "unsealed"):
        raise CliError(
            "#%d is not approved (%s); ask the human, then run "
            "'sdlc approve %d'" % (feature["number"], approval.reason, feature["number"])
        )
    problems = [
        problem for problem in acceptance_problems(feature.get("body"))
        if problem.level == "error"
    ]
    if problems:
        lines = ["#%d has invalid acceptance criteria; refusing to start work" % feature["number"]]
        lines.extend(
            "  %s %s #%d: %s"
            % (problem.level, problem.code, feature["number"], problem.detail)
            for problem in problems
        )
        raise CliError("\n".join(lines))
    tasks = sub_tasks(repo, feature)
    ready = [task for task in tasks if task_state(task) == "ready"]
    if ready:
        task = ready[0]
        print("#%d %s  (feature #%d)" % (task["number"], one_line(task.get("title") or ""), feature["number"]))
        return
    open_tasks = [task for task in tasks if task.get("state") != "CLOSED"]
    blocked = [
        "  #%d is blocked by %s"
        % (task["number"], ", ".join("#%d" % node["number"] for node in open_blockers(task)))
        for task in open_tasks
        if open_blockers(task)
    ]
    if blocked:
        raise CliError("no ready tasks for #%d\n%s" % (feature["number"], "\n".join(blocked)))
    if not open_tasks:
        raise CliError("no ready tasks for #%d: no open tasks" % feature["number"])
    raise CliError("no ready tasks for #%d: no task is status:todo" % feature["number"])


def approve_tree(feature, yes, root=None):
    prompt = "approve %s" % feature.id
    if not yes and not confirm(prompt):
        raise CliError("not approved")
    at = datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0).isoformat()
    try:
        flow.set_approval(feature.path, at)
    except (flow.FrontmatterError, OSError) as exc:
        raise CliError("cannot approve %s: %s" % (feature.path, exc))
    root = tree_root() if root is None else root
    released = 0
    for task in tree_feature_tasks(feature, flow.load(root)[0]):
        if task.data.get("status") != "proposed":
            continue
        try:
            flow.set_task_status(task.path, "todo")
        except (flow.FrontmatterError, OSError) as exc:
            raise CliError("cannot release %s: %s" % (task.path, exc))
        released += 1
    print("approved %s at %s (tree; pass --repo for the GitHub issue)" % (feature.id, at))
    print("released %d task(s)" % released)


def cmd_approve(args):
    if not args.yes and not sys.stdin.isatty():
        raise CliError("approve requires a TTY; pass --yes for a non-interactive approval")
    if not args.repo:
        root = tree_root()
        if not args.feature:
            raise CliError("approve needs a feature; pass --repo for the GitHub path")
        approve_tree(resolve_tree_feature(args.feature, root)[1], args.yes, root)
        return
    repo = args.repo
    feature = next_feature(repo, args.feature)
    if "type:feature" not in labels_of(feature):
        raise CliError("#%d is not a feature (missing type:feature); refusing to approve" % feature["number"])
    if feature.get("state") != "OPEN":
        raise CliError("#%d is %s; only open issues can be approved" % (feature["number"], feature.get("state")))
    digest = design_hash(feature.get("body"))
    if digest is None:
        raise CliError("#%d has no '## Design' section; refusing to approve" % feature["number"])
    problems = [
        problem for problem in acceptance_problems(feature.get("body"))
        if problem.level == "error"
    ]
    if problems:
        raise CliError(
            "\n".join(
                "#%d %s; refusing to approve" % (feature["number"], problem.refusal)
                for problem in problems
            )
        )
    criteria = criteria_hash(feature.get("body"))
    prompt = "approve #%d %r design sha256:%s" % (
        feature["number"], one_line(feature.get("title") or ""), digest
    )
    if not args.yes and not confirm(prompt):
        raise CliError("not approved")
    remove = ["status:needs-reapproval"] if "status:needs-reapproval" in labels_of(feature) else []
    backend = GH
    backend.edit_labels(repo, feature["number"], add=["status:approved"], remove=remove)
    backend.comment(
        repo,
        feature["number"],
        body="Approved design sha256:%s\nApproved criteria sha256:%s" % (digest, criteria),
    )
    print("approved #%d sha256:%s" % (feature["number"], digest))


def parse_created_url(output):
    # `gh issue create` has no --json; the printed URL is the only handle.
    match = re.search(r"https?://\S+/issues/(\d+)", output)
    if match is None:
        raise CliError("could not parse the issue URL from gh output: %r" % output.strip())
    return int(match.group(1)), match.group(0)


def cmd_new(args):
    name = split_repo(args.repo, "--repo")[1]
    title = args.title or args.slug.replace("-", " ")
    criteria = [text.strip() for text in (args.criterion or [])]
    if not criteria:
        raise CliError("sdlc new needs at least one --criterion")
    for index, text in enumerate(criteria, start=1):
        problem = criterion_problem(text)
        if problem:
            code, detail = problem
            raise CliError("criterion %d %s" % (index, detail))
    body = "## Design\n\nPending.\n\n## Plan\n\n- [ ] T1: Scope the design\n\n"
    body += "## Acceptance criteria\n\n"
    body += "".join("- [ ] %s\n" % text for text in criteria)
    output = GH.create_issue(
        registry_repo(),
        title,
        body,
        labels=["type:feature", "repo:%s" % name, "status:todo"],
    )
    number, url = parse_created_url(output)
    print("#%d %s" % (number, url))


def task_number_map(repo, feature):
    """Map T-labels to issue numbers from the plan body and sub-issue titles."""
    mapping = {}
    for line in (feature.get("body") or "").splitlines():
        match = re.match(r"\s*-\s*\[[ xX]\]\s*(T\d+[A-Za-z]?)\b.*?#(\d+)", line)
        if match:
            mapping[match.group(1).upper()] = int(match.group(2))
    for node in node_list(feature.get("subIssues")):
        title = node.get("title")
        if not title:
            title = fetch_issue(repo, node["number"], NODE_FIELDS).get("title") or ""
        match = re.match(r"\s*(T\d+[A-Za-z]?)\b", title)
        label = match.group(1).upper() if match else None
        if label and label not in mapping:
            mapping[label] = node["number"]
    return mapping


def resolve_needs(repo, feature, needs):
    tokens = [token.strip() for token in (needs or "").split(",") if token.strip()]
    if not tokens:
        return []
    numbers = []
    mapping = None
    for token in tokens:
        direct = re.fullmatch(r"#?(\d+)", token)
        if direct:
            numbers.append(int(direct.group(1)))
            continue
        label = re.fullmatch(r"[Tt](\d+[A-Za-z]?)", token)
        if label:
            if mapping is None:
                mapping = task_number_map(repo, feature)
            key = ("T%s" % label.group(1)).upper()
            if key in mapping:
                numbers.append(mapping[key])
                continue
        raise CliError("cannot resolve --needs token %r for #%d" % (token, feature["number"]))
    return numbers


def cmd_task_add(args):
    repo = registry_repo()
    feature = resolve_feature(repo, args.feature)
    blocked = resolve_needs(repo, feature, args.needs)
    output = GH.create_issue(
        repo,
        args.title,
        "Part of #%d." % feature["number"],
        labels=["status:todo"],
        parent=feature["number"],
        blocked_by=blocked,
    )
    number, url = parse_created_url(output)
    print("#%d %s" % (number, url))


def cmd_task_edit(args):
    repo = registry_repo()
    if not str(args.issue).isdigit():
        raise CliError("task edit takes an issue number, got %r" % args.issue)
    number = int(args.issue)
    if args.needs is None and args.title is None:
        raise CliError("task edit needs --needs or --title")
    feature = owning_feature(repo, number)
    task = fetch_issue(repo, number, TASK_FIELDS)
    current = [node["number"] for node in node_list(task.get("blockedBy"))]
    desired = current if args.needs is None else resolve_needs(repo, feature, args.needs)
    for blocker in desired:
        if blocker == number:
            raise CliError("refusing a cycle: #%d cannot be blocked by itself" % number)
    add = [blocker for blocker in desired if blocker not in current]
    remove = [blocker for blocker in current if blocker not in desired]
    for blocker in add:
        # An edge is a cycle when the task is already reachable from the blocker.
        path = blocker_path(repo, blocker, number)
        if path is not None:
            raise CliError(
                "refusing a cycle: #%d already depends on #%d (%s)"
                % (blocker, number, " -> ".join("#%d" % step for step in path))
            )
    GH.edit_task(
        repo, number, title=args.title, add_blocked_by=add, remove_blocked_by=remove
    )
    changes = ["blocked_by=%s" % desired]
    if args.title is not None:
        changes.insert(0, "title=%s" % one_line(args.title))
    print("#%d %s" % (number, " ".join(changes)))


TASK_TRANSITIONS = {
    "start": ("status:in-progress", ("status:todo",)),
    "done": ("status:done", ("status:todo", "status:in-progress")),
    "cancel": ("status:canceled", ("status:done", "status:todo", "status:in-progress")),
}


def set_status(repo, number, add, remove, close, kind):
    issue = fetch_issue(repo, number, NODE_FIELDS)
    labels = labels_of(issue)
    if issue.get("state") != "OPEN":
        raise CliError(
            "#%d is %s; only open issues can be acted on" % (number, issue.get("state"))
        )
    is_feature = "type:feature" in labels
    has_status = any(name.startswith("status:") for name in labels)
    if kind == "feature" and not is_feature:
        raise CliError("#%d is not a feature (no type:feature label)" % number)
    if kind == "task" and (is_feature or not has_status):
        raise CliError(
            "#%d is not a task (needs a status:* label and no type:feature)" % number
        )
    GH.edit_labels(
        repo, number, add=[add], remove=[name for name in remove if name in labels]
    )
    if close:
        GH.close_issue(repo, number)


def cmd_task_transition(action):
    def run(args):
        repo = registry_repo()
        if not str(args.issue).isdigit():
            raise CliError("task %s takes an issue number, got %r" % (action, args.issue))
        add, remove = TASK_TRANSITIONS[action]
        set_status(
            repo, int(args.issue), add, remove, close=action in ("done", "cancel"), kind="task"
        )
        print("#%s %s" % (args.issue, add))

    return run


def cmd_feature_transition(terminal):
    def run(args):
        repo = registry_repo()
        if terminal == "done":
            feature = GH.feature_graph(repo, resolve_number(repo, args.feature))
            open_tasks = [task for task in sub_tasks(repo, feature) if task.get("state") != "CLOSED"]
            if open_tasks:
                raise CliError(
                    "refusing to complete #%d: %d open task(s): %s"
                    % (
                        feature["number"],
                        len(open_tasks),
                        ", ".join("#%d" % task["number"] for task in open_tasks),
                    )
                )
        else:
            feature = resolve_feature(repo, args.feature)
        add = "status:%s" % terminal
        remove = tuple("status:%s" % name for name in ("todo", "in-progress", "done", "canceled") if name != terminal)
        set_status(repo, feature["number"], add, remove, close=True, kind="feature")
        print("#%d %s" % (feature["number"], add))

    return run


def cmd_review(args):
    repo = registry_repo()
    feature = resolve_feature(repo, args.feature)
    body = feature.get("body") or ""
    name = "issue-%d.md" % feature["number"]
    env = {key: value for key, value in os.environ.items() if key != "REVDIFF_OUTPUT"}
    try:
        proc = subprocess.run(
            ["revdiff", "--stdin", "--stdin-name", name, "--no-tree", "--wrap"],
            input=body,
            stdout=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            env=env,
        )
    except FileNotFoundError:
        raise CliError("revdiff not found on PATH")
    if proc.returncode not in (0, 10):
        raise CliError("revdiff exited %d" % proc.returncode)

    notes = parse_revdiff_annotations(proc.stdout)
    anchored = sorted({note.file for note in notes if note.file != name})
    if anchored:
        raise CliError(
            "revdiff anchored to %s, not %s: the body parsed as a diff"
            % (", ".join(anchored), name)
        )
    if not notes:
        print("no review notes (annotate in revdiff, then quit with q)")
        return
    existing = "\n".join(
        clean(comment.get("body") or "") for comment in feature.get("comments") or []
    )
    comment = render_review(
        feature["number"],
        feature.get("title") or "",
        body,
        notes,
        set(REVIEW_MARKER_RE.findall(existing)),
    )
    if not comment:
        print("no new review notes")
        return
    if args.dry_run:
        print(comment, end="")
        return
    url = GH.comment(repo, feature["number"], body=comment, body_file=True)
    print("posted review notes to #%d %s" % (feature["number"], url.strip()))
    print("tell the agent: read #%d" % feature["number"])


def cmd_comment(args):
    repo = registry_repo()
    feature = resolve_feature(repo, args.feature)
    GH.comment(repo, feature["number"], editor=True)


# --- file registry ------------------------------------------------------------


def _terminal_view(graph, width):
    """Draw the diagram through mermaid-ascii; fall back to text when it cannot fit."""
    import sdlc_render

    source = sdlc_render.to_mermaid(graph, style=False)
    if shutil.which("mermaid-ascii"):
        try:
            done = subprocess.run(
                ["mermaid-ascii", "-f", "-", "--max-width", str(width)],
                input=source,
                capture_output=True,
                text=True,
                timeout=10,
            )
        except (OSError, subprocess.TimeoutExpired):
            done = None
        if done is not None and done.returncode == 0 and "could not fit" not in done.stderr:
            return done.stdout.rstrip("\n")
    return sdlc_render.to_ascii(graph, width=width)


def cmd_graph(args):
    """Render the file registry; the renderer is optional, so import it here."""
    import sdlc_graph

    try:
        import sdlc_render
    except ImportError as exc:
        raise CliError("sdlc graph needs sdlc_render: %s" % exc)
    graph = sdlc_graph.view(sdlc_graph.load(args.dir), args.what)
    if args.format == "ascii":
        print(sdlc_render.to_ascii(graph, width=args.width))
    elif args.format == "terminal":
        print(_terminal_view(graph, args.width or 80))
    else:
        print(sdlc_render.to_mermaid(graph, style=not args.no_style))


def cmd_check(args):
    if args.features or args.repo:
        repo = args.repo or registry_repo()
        features = open_acceptance_issues(repo)
        findings = [item for feature in features for item in acceptance_findings(feature)]
        _report_acceptance(findings, features, repo)
        return
    import sdlc_graph

    graph = sdlc_graph.load(args.dir, args.repos_root)
    _report(sdlc_graph.check(graph, args.dir, args.repos_root), graph, args.dir)


def _report_acceptance(findings, features, repo):
    for finding in findings:
        print("%s  %s  %s: %s" % (finding.level, finding.code, finding.path, one_line(finding.message)))
    errors = sum(finding.level == "error" for finding in findings)
    if errors:
        raise CliError("%d error(s), %d finding(s) in %s" % (errors, len(findings), repo))
    print("ok: %d feature(s)" % len(features))


def cmd_drift(args):
    """The evidence gate: `check`'s findings, with an unresolvable repo an error."""
    import sdlc_graph

    if not args.repos_root:
        raise CliError("--repos-root must not be empty")
    graph = sdlc_graph.load(args.dir, args.repos_root)
    _report(sdlc_graph.drift(graph, args.dir, args.repos_root), graph, args.dir)


def _report(findings, graph, root):
    """One line per finding, then the verdict; any error fails the gate."""
    for finding in findings:
        print("%s  %s  %s: %s" % (finding.level, finding.code, finding.path, one_line(finding.message)))
    errors = sum(finding.level == "error" for finding in findings)
    if errors:
        raise CliError("%d error(s), %d finding(s) in %s" % (errors, len(findings), root))
    print("ok: %d nodes, %d edges" % (len(graph.nodes), len(graph.edges)))


# --- persistent fzf dashboard -------------------------------------------------


def tui_write(state, name, text):
    """Atomic and owner-only: helpers read these files while fzf reloads."""
    target = os.path.join(state, name)
    temporary = "%s.tmp.%d" % (target, os.getpid())
    descriptor = os.open(
        temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, "w") as handle:
        handle.write(text)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, target)


def tui_read(state, name):
    with open(os.path.join(state, name)) as handle:
        return handle.read()


def tui_read_or(state, name, default=""):
    try:
        return tui_read(state, name)
    except OSError:
        return default


# --- state-tree dashboard (read-only) ----------------------------------------

TUI_STATE_TERMINAL = ("done", "abandoned")


def tui_is_state(state):
    return os.path.isfile(os.path.join(state, "state.json"))


def parse_tui_state_mode(text):
    view, separator, raw = (text or "").strip().partition(":")
    if view == "tasks" and separator and raw and raw.isascii():
        return TuiMode("tasks", raw)
    return TuiMode("features", None)


def format_tui_state_mode(mode):
    return "features" if mode.view == "features" else "tasks:%s" % mode.feature


def tui_state_build(root):
    nodes, _ = flow.load(root)
    tasks = {}
    for node in nodes.values():
        if node.kind == "task" and isinstance(node.data.get("feature"), str):
            tasks.setdefault(node.data["feature"], []).append(node)
    features = []
    for node in sorted((item for item in nodes.values() if item.kind == "feature"),
                       key=lambda item: item.id):
        features.append({
            "id": node.id,
            "title": node.data.get("title") or "",
            "status": node.data.get("status") or "",
            "targets": [ref for ref in (node.data.get("targets") or [])
                        if isinstance(ref, str)],
            "principles": {
                ref: pin for ref, pin in (node.data.get("principles") or {}).items()
                if isinstance(ref, str) and isinstance(pin, str)
            },
            "body": node.body,
            "path": node.path,
            "tasks": [{
                "id": task.id,
                "title": task.data.get("title") or "",
                "status": task.data.get("status") or "",
                "blocked_by": [ref for ref in (task.data.get("blocked_by") or [])
                               if isinstance(ref, str)],
                "body": task.body,
                "path": task.path,
            } for task in sorted(tasks.get(node.id, []), key=lambda item: item.path)],
        })
    return {"root": root, "features": features}


def tui_state_load(state):
    try:
        snapshot = json.loads(tui_read(state, "state.json"))
    except (OSError, ValueError):
        return {"root": "", "features": []}
    return snapshot if isinstance(snapshot, dict) else {"root": "", "features": []}


def tui_state_tasks(snapshot):
    return {task["id"]: task for feature in snapshot.get("features") or []
            for task in feature.get("tasks") or []}


def tui_state_lookup(snapshot, key):
    for feature in snapshot.get("features") or []:
        if key == feature.get("id"):
            return feature, None
        for task in feature.get("tasks") or []:
            if key == task.get("id"):
                return feature, task
    return None, None


def tui_state_task_status(task, tasks_by_id):
    status = task.get("status") or "proposed"
    if status not in TUI_STATE_TERMINAL:
        for ref in task.get("blocked_by") or []:
            if (tasks_by_id.get(ref) or {}).get("status") not in TUI_STATE_TERMINAL:
                return "blocked"
    return status


def tui_state_feature_row(feature, tasks_by_id):
    tasks = feature.get("tasks") or []
    done = sum(1 for task in tasks
               if tui_state_task_status(task, tasks_by_id) == "done")
    targets = len(feature.get("targets") or [])
    return "%s\t[%s] %s  %s · %d/%d done · %d target%s" % (
        feature["id"], feature.get("status") or "?", feature["id"],
        one_line(feature.get("title") or ""), done, len(tasks), targets,
        "" if targets == 1 else "s",
    )


def tui_state_task_row(task, tasks_by_id):
    status = tui_state_task_status(task, tasks_by_id)
    blockers = task.get("blocked_by") or []
    suffix = "  <- %s" % ", ".join(blockers) if status == "blocked" and blockers else ""
    return "%s\t[%s] %s  %s%s" % (
        task["id"], status, task["id"], one_line(task.get("title") or ""), suffix,
    )


def tui_state_rows(state):
    snapshot = tui_state_load(state)
    mode = parse_tui_state_mode(tui_read_or(state, "mode"))
    tasks_by_id = tui_state_tasks(snapshot)
    if mode.view == "features":
        return [tui_state_feature_row(feature, tasks_by_id)
                for feature in snapshot.get("features") or []]
    feature, _ = tui_state_lookup(snapshot, mode.feature)
    if feature is None:
        return []
    return [tui_state_task_row(task, tasks_by_id)
            for task in feature.get("tasks") or []]


def tui_state_task_preview(feature, task, tasks_by_id):
    lines = [
        task["id"],
        "status=%s" % tui_state_task_status(task, tasks_by_id),
        "feature=%s" % feature["id"],
    ]
    blockers = task.get("blocked_by") or []
    if blockers:
        lines.append("blocked_by=%s" % ", ".join(blockers))
    if task.get("body"):
        lines.append("")
        lines += [clean(line) for line in task["body"].splitlines()]
    return "\n".join(lines)


def tui_state_feature_preview(feature, tasks_by_id):
    targets = feature.get("targets") or []
    principles = feature.get("principles") or {}
    lines = [
        feature["id"],
        "status=%s" % (feature.get("status") or "?"),
        "targets=%s" % (", ".join(targets) or "-"),
    ]
    if principles:
        lines.append("principles:")
        lines += ["  %s = %s" % (ref, principles[ref]) for ref in sorted(principles)]
    else:
        lines.append("principles=-")
    for title in ("Intent", "Delta"):
        text = flow.section(feature.get("body") or "", title)
        if not text:
            continue
        lines += ["", "── %s ──" % title]
        lines += [clean(line) for line in text.splitlines()]
    return "\n".join(lines)


def tui_state_preview(state, key):
    snapshot = tui_state_load(state)
    feature, task = tui_state_lookup(snapshot, key)
    if feature is None:
        return "(not in the state tree; ctrl-r to refresh)"
    tasks_by_id = tui_state_tasks(snapshot)
    if task is None:
        return tui_state_feature_preview(feature, tasks_by_id)
    return tui_state_task_preview(feature, task, tasks_by_id)


def tui_state_header(state):
    error = one_line(tui_read_or(state, "error").strip())
    prefix = "! %s\n" % error if error else ""
    snapshot = tui_state_load(state)
    root = one_line(snapshot.get("root") or "")
    mode = parse_tui_state_mode(tui_read_or(state, "mode"))
    if mode.view == "features":
        return (prefix + "sdlc state · read-only · %s\n"
                "enter:open esc:quit ctrl-r:refresh" % root)
    feature, _ = tui_state_lookup(snapshot, mode.feature)
    name = one_line(feature["id"] if feature else mode.feature or "")
    return (prefix + "sdlc state · read-only · %s · %s\n"
            "enter:open esc:back ctrl-r:refresh" % (root, name))


def tui_state_bindings(state):
    reload = tui_reload(state)
    return [
        "enter:execute(%s {1})+%s+pos(1)" % (tui_command("key", "enter"), reload),
        "esc:transform(%s)" % tui_command("escape"),
        "ctrl-r:execute-silent(%s)+%s" % (tui_command("key", "refresh"), reload),
    ]


def tui_state_escape(state):
    if parse_tui_state_mode(tui_read_or(state, "mode")).view == "features":
        return "abort"
    return "execute-silent(%s)+%s" % (tui_command("key", "back"), tui_reload(state))


def tui_state_refresh(state):
    root = tui_state_load(state).get("root") or ""
    if not root or not flow.is_state_tree(root):
        tui_write(state, "error", "no state tree at %s" % (root or "(unknown)"))
        return False
    try:
        tui_write(state, "state.json", json.dumps(tui_state_build(root)))
    except OSError as exc:
        tui_write(state, "error", one_line(str(exc)))
        return False
    tui_write(state, "error", "")
    return True


def tui_state_signature(root):
    """Cheap identity of the state files: path, mtime, size; None if no tree."""
    if not root or not flow.is_state_tree(root):
        return None
    signature = []
    for _, path in flow.sources(root):
        try:
            info = os.stat(path)
        except OSError:
            continue
        signature.append((path, info.st_mtime_ns, info.st_size))
    return tuple(signature)


def tui_state_tick(state, previous):
    """One watch tick: rebuild only when a state file moved. Returns (scan, changed)."""
    root = tui_state_load(state).get("root") or ""
    signature = tui_state_signature(root)
    if signature is None or signature == previous:
        return previous, False
    if not tui_state_refresh(state):
        return previous, False
    tui_write_list(state)
    return signature, True


def tui_state_notify(state):
    """Tell the running fzf to reload; a missing or late socket is not fatal."""
    action = tui_reload(state).encode()
    request = (
        b"POST / HTTP/1.1\r\nHost: localhost\r\n"
        b"Content-Length: " + str(len(action)).encode() +
        b"\r\nConnection: close\r\n\r\n" + action
    )
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
            connection.settimeout(0.5)
            connection.connect(os.path.join(state, TUI_SOCKET_NAME))
            connection.sendall(request)
            connection.recv(1024)
    except OSError:
        return False
    return True


def tui_state_watch(state, stop, interval=None):
    """Scan the state checkout until `stop`, reloading on every real change."""
    interval = TUI_WATCH_INTERVAL if interval is None else interval
    previous = tui_state_signature(tui_state_load(state).get("root") or "")
    while not stop.wait(interval):
        previous, changed = tui_state_tick(state, previous)
        if changed:
            tui_state_notify(state)


def tui_state_open(snapshot, task):
    root = snapshot.get("root") or ""
    path = task.get("path") or ""
    if not path or not root:
        raise CliError("%s has no file in the state tree; ctrl-r to refresh"
                       % task.get("id"))
    real_root = os.path.realpath(root)
    if os.path.commonpath([real_root, os.path.realpath(path)]) != real_root:
        raise CliError("refusing to open %r outside the state tree" % path)
    open_editor(path)


def tui_state_key(state, action, value=None):
    mode = parse_tui_state_mode(tui_read_or(state, "mode"))
    snapshot = tui_state_load(state)
    if action == "back":
        tui_write(state, "mode", format_tui_state_mode(TuiMode("features", None)))
        tui_write_list(state)
        return 0
    if action == "refresh":
        if tui_state_refresh(state):
            tui_write_list(state)
            return 0
        return 1
    if action == "enter":
        feature, task = tui_state_lookup(snapshot, value)
        if feature is None:
            return 0
        if task is not None:
            tui_state_open(snapshot, task)
            return 0
        if mode.view == "features":
            tui_write(state, "mode",
                      format_tui_state_mode(TuiMode("tasks", feature["id"])))
            tui_write_list(state)
        return 0
    raise CliError("state mode is read-only; unknown tui action: %s" % action)


def tui_rows(state):
    return tui_state_rows(state)


def tui_write_list(state):
    rows = tui_rows(state)
    tui_write(state, "list", "\n".join(rows) + ("\n" if rows else ""))
    return rows


def tui_header(state):
    return tui_state_header(state)


def tui_preview(state, key):
    return tui_state_preview(state, key)


def tui_command(*args):
    return " ".join(shlex.quote(part) for part in
                    (sys.executable, os.path.abspath(__file__), "_tui") + args)


def tui_reload(state):
    return "reload(cat %s)+transform-header(%s)" % (
        shlex.quote(os.path.join(state, "list")), tui_command("header"))


def tui_bindings(state):
    return tui_state_bindings(state)


def tui_escape(state):
    return tui_state_escape(state)


def tui_refresh(state):
    return tui_state_refresh(state)


def tui_key(state, action, value=None):
    return tui_state_key(state, action, value)


def tui_state_from_env():
    state = os.environ.get("SDLC_TUI_STATE")
    if not state:
        raise CliError("SDLC_TUI_STATE is not set; run `sdlc tui`")
    return state


def tui_state_root(path=None):
    if path:
        return flow.state_root(os.path.abspath(path))[0]
    # The shell env names the machine's state checkout ($AI_SDLC_STATE); the
    # working directory is the fallback, so running the dashboard from anywhere
    # still lands on the stack.
    named = os.environ.get("AI_SDLC_STATE")
    if named and flow.is_state_tree(named):
        return os.path.abspath(named)
    return flow.state_root(os.getcwd())[0]


def cmd_tui(args):
    provided = os.environ.get("SDLC_TUI_STATE")
    root = tui_state_root(getattr(args, "state", None))
    if root is None or not flow.is_state_tree(root):
        raise CliError("no state tree found; pass --state or set $AI_SDLC_STATE")
    if provided:
        if not os.path.isdir(provided) or os.path.islink(provided):
            raise CliError("SDLC_TUI_STATE must be an existing directory")
        info = os.stat(provided)
        if info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise CliError("SDLC_TUI_STATE must be an owner-only directory")
        state = provided
    else:
        runtime = os.environ.get("XDG_RUNTIME_DIR")
        base = runtime if runtime and os.path.isdir(runtime) else None
        state = tempfile.mkdtemp(prefix="sdlc-tui-", dir=base)
    os.environ["SDLC_TUI_STATE"] = state
    socket_path = os.path.join(state, TUI_SOCKET_NAME)
    try:
        tui_write(state, "state.json", json.dumps(tui_state_build(root)))
        tui_write(state, "error", "")
        tui_write(state, "mode", format_tui_state_mode(TuiMode("features", None)))
        rows = tui_write_list(state)
        try:
            os.unlink(socket_path)
        except FileNotFoundError:
            pass
        extra = list(TUI_FZF_FLAGS)
        # The socket sits in the owner-only state dir; unsafe is what lets the
        # watcher drive `reload`, which executes the list and header commands.
        extra += ["--listen-unsafe", "--listen=%s" % socket_path]
        for binding in tui_bindings(state):
            extra += ["--bind", binding]
        stop = threading.Event()
        watcher = threading.Thread(
            target=tui_state_watch, args=(state, stop), daemon=True)
        watcher.start()
        try:
            fzf(rows, tui_header(state),
                preview="%s {1}" % tui_command("preview"), extra=extra)
        finally:
            stop.set()
            watcher.join(timeout=TUI_WATCH_INTERVAL + 1)
    finally:
        try:
            os.unlink(socket_path)
        except OSError:
            pass
        if not provided:
            shutil.rmtree(state, ignore_errors=True)
            os.environ.pop("SDLC_TUI_STATE", None)


def tui_callback(argv):
    if not argv:
        raise CliError("_tui needs a callback")
    kind, rest = argv[0], argv[1:]
    state = tui_state_from_env()
    if kind == "key" and rest:
        return tui_key(state, rest[0], rest[1] if len(rest) > 1 else None)
    if kind == "preview" and len(rest) == 1:
        print(tui_preview(state, rest[0]))
        return 0
    if kind == "header" and not rest:
        print(tui_header(state))
        return 0
    if kind == "escape" and not rest:
        print(tui_escape(state))
        return 0
    raise CliError("unknown _tui callback: %s" % " ".join(argv))


def feature_arg(parser, required=True, help_text="issue number or title substring"):
    parser.add_argument("feature", nargs=None if required else "?", help=help_text)


def registry_dir_arg(parser):
    parser.add_argument(
        "--dir",
        default=DEFAULT_REGISTRY_DIR,
        help="registry root (default %(default)s)",
    )


def repos_root_arg(parser, required=False):
    parser.add_argument(
        "--repos-root",
        required=required,
        metavar="DIR",
        help="resolve evidence in other repos under DIR, e.g. ~/src",
    )


def build_parser():
    parser = argparse.ArgumentParser(
        prog="ai-sdlc",
        description="Stateless SDLC control plane over GitHub Issues (registry: $SDLC_REPO).",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("list", help="list features")
    p.add_argument("--all", action="store_true", help="include closed, done, and canceled")
    p.add_argument("--repo", help="registry repo (default $SDLC_REPO)")
    p.add_argument(
        "--format",
        choices=("human", "path", "json"),
        default="human",
        help="output format; path is tab-separated id, title, status, location "
             "(repo on GitHub, file path in the tree)",
    )
    p.set_defaults(fn=cmd_list)

    p = sub.add_parser("show", help="print a feature body and comments")
    feature_arg(p)
    p.add_argument("--repo", help="registry repo; forces the GitHub path")
    p.set_defaults(fn=cmd_show)

    p = sub.add_parser("status", help="approval and task state of a feature")
    feature_arg(p)
    p.add_argument("--repo", help="registry repo; forces the GitHub path")
    p.set_defaults(fn=cmd_status)

    p = sub.add_parser("next", help="print the next ready task (state tree: first feature by id)")
    feature_arg(p, required=False)
    p.add_argument("--repo", help="registry repo; forces the GitHub path")
    p.set_defaults(fn=cmd_next)

    p = sub.add_parser("rank", help="rank active features by metadata")
    p.add_argument("--json", action="store_true", help="emit JSON rows")
    p.add_argument("--theme", choices=RANKING_THEMES, help="only this theme")
    p.set_defaults(fn=cmd_rank)

    p = sub.add_parser("approve", help="record human approval of the design")
    feature_arg(p, required=False)
    p.add_argument("--yes", action="store_true", help="skip the TTY confirmation")
    p.add_argument("--repo", help="registry repo; forces the GitHub path")
    p.set_defaults(fn=cmd_approve)

    p = sub.add_parser("new", help="create a feature issue")
    p.add_argument("slug")
    p.add_argument("--repo", required=True, help="code repo the feature belongs to")
    p.add_argument("--title")
    p.add_argument(
        "--criterion",
        action="append",
        metavar="TEXT",
        help="observable acceptance criterion; repeat for each (at least one)",
    )
    p.set_defaults(fn=cmd_new)

    task = sub.add_parser("task", help="manage task sub-issues")
    task_sub = task.add_subparsers(dest="task_command", required=True)
    p = task_sub.add_parser("add", help="create a task sub-issue")
    feature_arg(p, help_text="feature issue number or title substring")
    p.add_argument("title")
    p.add_argument("--needs", help="comma-separated T-labels or issue numbers")
    p.set_defaults(fn=cmd_task_add)
    p = task_sub.add_parser("edit", help="replace a task's blockers or title")
    p.add_argument("issue")
    p.add_argument("--needs", help="comma-separated T-labels or issue numbers; replaces the edges")
    p.add_argument("--title")
    p.set_defaults(fn=cmd_task_edit)
    for action, help_text in (
        ("start", "mark a task in progress"),
        ("done", "mark a task done and close it"),
        ("cancel", "cancel a task and close it"),
    ):
        p = task_sub.add_parser(action, help=help_text)
        p.add_argument("issue")
        p.set_defaults(fn=cmd_task_transition(action))

    p = sub.add_parser("complete", help="close a feature as done")
    feature_arg(p)
    p.set_defaults(fn=cmd_feature_transition("done"))

    p = sub.add_parser("cancel", help="close a feature as canceled")
    feature_arg(p)
    p.set_defaults(fn=cmd_feature_transition("canceled"))

    p = sub.add_parser("tui", help="open the persistent fzf dashboard")
    p.add_argument("--state", metavar="PATH",
                   help="state checkout (default: resolve from the working directory)")
    p.set_defaults(fn=cmd_tui)

    p = sub.add_parser("review", help="review a feature body in revdiff and post the notes")
    feature_arg(p)
    p.add_argument("--dry-run", action="store_true", help="print the comment instead of posting")
    p.set_defaults(fn=cmd_review)

    p = sub.add_parser("comment", help="comment on a feature in $EDITOR")
    feature_arg(p)
    p.set_defaults(fn=cmd_comment)

    p = sub.add_parser("graph", help="render the file registry")
    registry_dir_arg(p)
    p.add_argument("--format", choices=("mermaid", "ascii", "terminal"), default="mermaid")
    p.add_argument("--what", choices=("all", "work", "decisions"), default="all",
                   help="render the whole graph, the work alone, or the decisions alone")
    p.add_argument("--width", type=int, default=0, help="bound the view to N columns")
    # Terminal renderers treat `class` lines as nodes; drop them for a clean picture.
    p.add_argument("--no-style", action="store_true", help="omit classDef/class lines")
    p.set_defaults(fn=cmd_graph)

    p = sub.add_parser("check", help="report findings in the file registry")
    registry_dir_arg(p)
    repos_root_arg(p)
    p.add_argument(
        "--features",
        action="store_true",
        help="check open GitHub features for acceptance criteria instead",
    )
    p.add_argument("--repo", help="registry repo for --features (default $SDLC_REPO)")
    p.set_defaults(fn=cmd_check)

    p = sub.add_parser("drift", help="report decision evidence that drifted from the code")
    registry_dir_arg(p)
    repos_root_arg(p, required=True)
    p.set_defaults(fn=cmd_drift)

    return parser


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    try:
        # The fzf callback protocol stays out of argparse so --help never
        # advertises an interface only fzf's bindings call.
        if argv[:1] == ["_tui"]:
            return tui_callback(argv[1:])
        else:
            args = build_parser().parse_args(argv or ["--help"])
            args.fn(args)
    except CliError as exc:
        sys.stderr.write("%s\n" % exc)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
