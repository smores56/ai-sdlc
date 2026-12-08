#!/usr/bin/env python3
"""flow - a file-based SDLC.

Principles are throughlines. Designs are projections of desired state, made of
checkable claims over a declared scope. Decisions are current context, deleted
when they retire. Features are deltas that must land as claims. `dream`
reconciles the projection with the world; the pass edits in place, so git is the
audit.
"""
from __future__ import annotations

import argparse
import datetime
import fnmatch
import glob as globmod
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import tomllib
from dataclasses import dataclass

FENCE = "+++"
CHECK_KINDS = ("grep", "file", "cmd", "judgement")
EXPECTS = ("present", "absent")
DECISION_STATUSES = ("proposed", "accepted")
FEATURE_STATUSES = ("proposed", "active", "review", "done", "abandoned")
TASK_STATUSES = ("proposed", "todo", "active", "done", "abandoned")
DESIGN_STATES = ("draft", "current", "retired")
IDEA_STATUSES = ("open", "spiking", "parked", "answered")
IDEA_NEXT = ("research", "spike", "prototype", "design")
STATE_DIRS = ("principles", "designs", "features", "ideas")
NODE_FILES = ("feature.md", "task.md", "design.md",
              "principle.md", "decision.md", "idea.md")
# Tool-written state lives in state.json; frontmatter keeps structure only.
STATE_KEYS = ("status", "approval", "lands", "priority", "verified")


class FrontmatterError(Exception):
    pass


class CheckError(Exception):
    pass


@dataclass
class Node:
    id: str
    kind: str
    path: str
    data: dict
    body: str
    legacy: bool = False


@dataclass
class Finding:
    code: str
    level: str
    message: str
    path: str = ""
    node: str = ""


def rel(root, path):
    return os.path.relpath(path, root)


def read(path):
    with open(path, encoding="utf-8", errors="ignore") as handle:
        return handle.read()


def fence_end(lines):
    """Index of the closing fence, or None when the block is unterminated."""
    return next((i for i in range(1, len(lines)) if lines[i].strip() == FENCE), None)


def parse(path):
    lines = read(path).splitlines()
    data, end = parse_lines(lines)
    return data, "\n".join(lines[end + 1:]).strip("\n")


def blob(path):
    """Git's content address: the identity a pin freezes."""
    with open(path, "rb") as handle:
        data = handle.read()
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


def _toml_key(key):
    return key if re.fullmatch(r"[A-Za-z0-9_-]+", key) else json.dumps(key)


def _toml_value(value):
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return repr(value)
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, list):
        return "[%s]" % ", ".join(_toml_value(item) for item in value)
    if isinstance(value, dict):
        if not value:
            return "{}"
        return "{ %s }" % ", ".join(
            "%s = %s" % (_toml_key(key), _toml_value(item))
            for key, item in value.items())
    return json.dumps(str(value), ensure_ascii=False)


def _toml_multiline(value):
    escaped = value.replace("\\", "\\\\").replace('"""', '\\"""')
    if escaped.endswith('"') and not escaped.endswith('\\"'):
        escaped = escaped[:-1] + '\\"'
    return '"""\n%s"""' % escaped


def frontmatter_text(data, body):
    """Render a node: scalars first, then `[[array]]` tables, then the prose."""
    scalars, tables = [], []
    for key, value in data.items():
        if isinstance(value, list) and value and all(
                isinstance(item, dict) for item in value):
            tables.append((key, value))
            continue
        if key == "verify" and isinstance(value, str):
            scalars.append("verify = %s" % _toml_multiline(value))
        else:
            scalars.append("%s = %s" % (_toml_key(key), _toml_value(value)))
    for key, items in tables:
        for item in items:
            scalars.append("[[%s]]" % _toml_key(key))
            for name, value in item.items():
                # No spaces around `=` for table fields: a claim's `id` must not
                # read as the node-level id a grep or a reader looks for.
                scalars.append("%s=%s" % (_toml_key(name), _toml_value(value)))
    text = "\n".join([FENCE, *scalars, FENCE])
    return text + "\n\n" + body.strip("\n") + "\n"


def split_verify(body):
    """(verify text, remaining prose) from a task's leading `Verify:` block."""
    lines = body.splitlines()
    for index, line in enumerate(lines):
        stripped = line.strip()
        if stripped.startswith("Verify:"):
            first = stripped[len("Verify:"):].strip()
            block = ([first] if first else []) + lines[index + 1:]
            return ("\n".join(block).strip("\n"),
                    "\n".join(lines[:index]).strip("\n"))
    return None, body.strip("\n")


def _md(directory):
    try:
        names = sorted(os.listdir(directory))
    except FileNotFoundError:
        return []
    return [os.path.join(directory, n) for n in names if n.endswith(".md") and not n.startswith(".")]


def _dirs(directory):
    try:
        names = sorted(os.listdir(directory))
    except FileNotFoundError:
        return []
    return [os.path.join(directory, n) for n in names
            if os.path.isdir(os.path.join(directory, n)) and not n.startswith(".")]


def _parts(path):
    return os.path.normpath(path).replace(os.sep, "/").split("/")


def path_id(root, kind, path):
    """The id a directory-layout node gets from its path, or None."""
    parts = _parts(os.path.relpath(path, root))
    if kind == "principle" and len(parts) == 3 and parts[0] == "principles" \
            and parts[2] == "principle.md":
        return "principle:" + parts[1]
    if kind == "design" and len(parts) == 3 and parts[0] == "designs" \
            and parts[2] == "design.md":
        return "design:" + parts[1]
    if kind == "decision" and len(parts) == 5 and parts[0] == "designs" \
            and parts[2] == "decisions" and parts[4] == "decision.md":
        return "decision:" + parts[3]
    if kind == "feature" and len(parts) == 3 and parts[0] == "features" \
            and parts[2] == "feature.md":
        return "feature:" + parts[1]
    if kind == "task" and len(parts) == 5 and parts[0] == "features" \
            and parts[2] == "tasks" and parts[4] == "task.md":
        return "task:" + parts[3]
    if kind == "idea" and len(parts) == 3 and parts[0] == "ideas" \
            and parts[2] == "idea.md":
        return "idea:" + parts[1]
    return None


def _component_id(path, head, marker, kind):
    """The id of the node whose path holds `<head>/<slug>/<marker>`."""
    parts = _parts(path)
    for index in range(len(parts) - 2, -1, -1):
        if parts[index] == head and parts[index + 1] and marker in parts[index + 2:]:
            return "%s:%s" % (kind, parts[index + 1])
    return None


def task_feature_id(path):
    """A task under `features/<f>/tasks/` belongs to `feature:<f>`."""
    return _component_id(path, "features", "tasks", "feature")


def decision_design_id(path):
    """A decision under `designs/<d>/decisions/` belongs to `design:<d>`."""
    return _component_id(path, "designs", "decisions", "design")


def slug(node_id):
    return node_id.split(":", 1)[1]


def sources(root):
    """(kind, path, legacy) for every node; old flat files stay readable."""
    found = []
    principles = os.path.join(root, "principles")
    found += [("principle", p, True) for p in _md(principles)]
    for group in _dirs(principles):
        node = os.path.join(group, "principle.md")
        if os.path.isfile(node):
            found.append(("principle", node, False))
    designs = os.path.join(root, "designs")
    found += [("design", p, True) for p in _md(designs)]
    for group in _dirs(designs):
        node = os.path.join(group, "design.md")
        if os.path.isfile(node):
            found.append(("design", node, False))
        else:
            found += [("design", p, True) for p in _md(group)]
        for decision in _dirs(os.path.join(group, "decisions")):
            node = os.path.join(decision, "decision.md")
            if os.path.isfile(node):
                found.append(("decision", node, False))
    found += [("decision", p, True) for p in _md(os.path.join(root, "decisions"))]
    for idea in _dirs(os.path.join(root, "ideas")):
        found.append(("idea", os.path.join(idea, "idea.md"), False))
    for feature in _dirs(os.path.join(root, "features")):
        found.append(("feature", os.path.join(feature, "feature.md"), False))
        tasks = os.path.join(feature, "tasks")
        found += [("task", p, True) for p in _md(tasks)]
        for task in _dirs(tasks):
            node = os.path.join(task, "task.md")
            if os.path.isfile(node):
                found.append(("task", node, False))
    return [(kind, path, legacy) for kind, path, legacy in found if os.path.isfile(path)]


def load(root):
    nodes, findings = {}, []
    for kind, path, legacy in sources(root):
        try:
            data, body = parse(path)
        except (FrontmatterError, OSError, UnicodeDecodeError) as exc:
            findings.append(Finding("bad-frontmatter", "error", str(exc), rel(root, path)))
            continue
        if legacy:
            nid = data.get("id")
        else:
            nid = path_id(root, kind, path)
        if not isinstance(nid, str) or not nid.startswith(kind + ":"):
            findings.append(Finding("bad-frontmatter", "error",
                                    'id must be "%s:<slug>"' % kind, rel(root, path)))
            continue
        if nid in nodes:
            findings.append(Finding("duplicate-id", "error", "%s is defined twice" % nid,
                                    rel(root, path)))
            continue
        state_data, state_findings = read_state(path, root)
        findings.extend(state_findings)
        data.update(state_data)
        nodes[nid] = Node(nid, kind, path, data, body, legacy)
    return nodes, findings


def config(root):
    path = os.path.join(root, "flow.toml")
    if not os.path.exists(path):
        return {}
    with open(path, "rb") as handle:
        return tomllib.load(handle)


def configured_state(root, cfg):
    """A flow.toml may name the state checkout it configures instead of being one."""
    for table in (cfg, cfg.get("repos") or {}):
        if not isinstance(table, dict):
            continue
        value = table.get("state")
        if isinstance(value, dict):
            value = value.get("root")
        if isinstance(value, str) and value:
            return os.path.normpath(os.path.join(root, value))
    return None


def _safe_config(root):
    try:
        return config(root)
    except (OSError, tomllib.TOMLDecodeError):
        return {}


def is_state_tree(root):
    """A state checkout carries flow.toml; one that names another state does not."""
    if not os.path.isfile(os.path.join(root, "flow.toml")):
        return False
    return configured_state(root, _safe_config(root)) is None


def sibling_state(root):
    """The checkout beside `root` whose flow.toml names it as its tool."""
    parent = os.path.dirname(root)
    try:
        names = sorted(os.listdir(parent))
    except OSError:
        return None
    for name in names:
        candidate = os.path.join(parent, name)
        if candidate == root or not os.path.isdir(candidate):
            continue
        tool = (_safe_config(candidate).get("repos") or {}).get("tool")
        if not isinstance(tool, str) or not tool:
            continue
        if os.path.realpath(os.path.join(candidate, tool)) == os.path.realpath(root):
            return candidate
    return None


def state_root(start):
    """Resolve the state checkout to read.

    A state tree reads itself. Otherwise flow.toml here may name a state, or a
    sibling checkout's flow.toml may name this directory as its tool. Returns
    (state root or None, a root that was named but is not a state tree).
    """
    root = os.path.abspath(start)
    if is_state_tree(root):
        return root, None
    named = configured_state(root, _safe_config(root))
    if named:
        return (named if is_state_tree(named) else None), named
    beside = sibling_state(root)
    if beside:
        return (beside if is_state_tree(beside) else None), beside
    return None, None


def resolve(root, cfg, entry):
    """Split `repo:glob` into (repo name, checkout, glob). bare glob = the root."""
    if ":" in entry:
        name, pattern = entry.split(":", 1)
        base = (cfg.get("repos") or {}).get(name)
        if base is None:
            return None, None, entry
        return name, os.path.normpath(os.path.join(repo_root(root), base)), pattern
    return "home", root, entry


def matches(pattern, relpath):
    """One matcher for scope and claim paths, so they cannot disagree."""
    if globmod.has_magic(pattern):
        return fnmatch.fnmatch(relpath, pattern)
    return relpath == pattern or relpath.startswith(pattern.rstrip("/") + "/")


def expand(root, cfg, entry):
    _, repo, pattern = resolve(root, cfg, entry)
    if repo is None or not pattern:
        return []
    out = []
    for base, dirs, files in os.walk(repo):
        dirs[:] = [d for d in dirs if d != ".git"]
        for name in files:
            full = os.path.join(base, name)
            if matches(pattern, os.path.relpath(full, repo)):
                out.append(full)
    return sorted(out)


def git(repo, *args):
    # A hook inherits its repo's GIT_DIR; that must not redirect -C into another checkout.
    env = {key: value for key, value in os.environ.items()
           if key not in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE")}
    proc = subprocess.run(["git", "-C", repo, *args], env=env, capture_output=True, text=True)
    return proc.stdout.strip() if proc.returncode == 0 else None


def repo_root(root):
    """`[repos]` paths are relative to the main checkout, not one of its worktrees."""
    common = git(root, "rev-parse", "--git-common-dir")
    if common is None:
        return os.getcwd()
    # git answers with the real path (`/private/...` on macOS); re-anchor that
    # on the caller's spelling so resolved repo paths stay in its namespace.
    absolute = os.path.abspath(root)
    common = os.path.normpath(os.path.join(absolute, common))
    relative = os.path.relpath(common, os.path.realpath(root))
    return os.path.dirname(os.path.normpath(os.path.join(absolute, relative)))


def toplevel(repo):
    """git reports diff paths from the repository root, which a sub-checkout is not."""
    return git(repo, "rev-parse", "--show-toplevel") or repo


def commit_exists(repo, sha):
    return git(repo, "rev-parse", "--verify", "--quiet", "%s^{commit}" % sha) is not None


def refs(node, field):
    values = node.data.get(field)
    if isinstance(values, str):
        return [values] if values else []
    if isinstance(values, list):
        return [value for value in values if isinstance(value, str) and value]
    return []


def article(word):
    return "an" if word[:1].lower() in "aeiou" else "a"


def dangling(nodes, found, node, kind, field, code, level="error"):
    for ref in refs(node, field):
        target = nodes.get(ref)
        if target is None:
            found.append(Finding(code, level, "%s names missing %s" % (node.id, ref),
                                 node.path, node.id))
        elif target.kind != kind:
            found.append(Finding(
                code, level,
                "%s names %s, which is %s %s, not %s %s"
                % (node.id, ref, article(target.kind), target.kind,
                   article(kind), kind),
                node.path, node.id))


def blocker_cycles(nodes):
    """Distinct cycles among task blocked_by edges, each as ids in order."""
    edges = {}
    for nid, node in nodes.items():
        if node.kind != "task":
            continue
        blocked = node.data.get("blocked_by")
        if not isinstance(blocked, list):
            continue
        edges[nid] = [ref for ref in blocked if isinstance(ref, str)
                      and ref in nodes and nodes[ref].kind == "task"]
    cycles, seen, state, stack = [], set(), {}, []

    def canonical(cycle):
        pivot = min(range(len(cycle)), key=lambda index: cycle[index])
        return tuple(cycle[pivot:] + cycle[:pivot])

    def visit(nid):
        state[nid] = 1
        stack.append(nid)
        for ref in edges.get(nid, ()):
            if state.get(ref) == 1:
                cycle = stack[stack.index(ref):]
                key = canonical(cycle)
                if key not in seen:
                    seen.add(key)
                    cycles.append(cycle)
            elif state.get(ref, 0) == 0:
                visit(ref)
        stack.pop()
        state[nid] = 2

    for nid in sorted(edges):
        if state.get(nid, 0) == 0:
            visit(nid)
    return cycles


def pins(root, nodes, found, node, field="principles"):
    values = node.data.get(field) or {}
    if not isinstance(values, dict):
        found.append(Finding("bad-frontmatter", "error", "%s must be a table of id = sha" % field,
                             node.path, node.id))
        return
    for ref, sha in values.items():
        target = nodes.get(ref)
        if target is None:
            found.append(Finding("dangling-pin", "error", "%s pins missing %s" % (node.id, ref),
                                 node.path, node.id))
            continue
        actual = blob(target.path)
        if sha != actual:
            found.append(Finding(
                "pin-drift", "error",
                "%s pinned %s at %s, now %s: the claim changed under the pin"
                % (node.id, ref, str(sha)[:12], actual[:12]), node.path, node.id))


def targeting(nodes, design_id):
    """True while a proposed or active feature is building this design's claims."""
    return any(node.kind == "feature"
               and node.data.get("status") in ("proposed", "active")
               and design_id in (node.data.get("targets") or [])
               for node in nodes.values())


def design_age_hours(root, path):
    """Hours since the design's last commit; None when the state is not a repo."""
    out = git(root, "log", "-1", "--format=%ct", "--", os.path.relpath(path, root))
    if not out or not out.isdigit():
        return None
    return (time.time() - int(out)) / 3600.0


def justified(node):
    """A decision names what it justifies: `design:x` or `design:x#C1`."""
    values = node.data.get("justifies")
    return [v for v in values if isinstance(v, str)] if isinstance(values, list) else []


def section(body, title):
    """The text under `## <title>`, or "" when the section is absent or empty."""
    match = re.search(r"(?ms)^##\s+%s\s*$(.*?)(?=^##\s|\Z)" % re.escape(title), body)
    return match.group(1).strip() if match else ""


def claim_list(node):
    claims = node.data.get("claims")
    return claims if isinstance(claims, list) else []


def _iso_timestamp(value):
    if not isinstance(value, str) or "T" not in value:
        return False
    try:
        datetime.datetime.fromisoformat(value)
    except (ValueError, TypeError):
        return False
    return True


def valid_approval(value):
    """A stamp is exactly `{ at = <ISO-8601 timestamp>, sha = <64 hex> }`."""
    if not isinstance(value, dict) or set(value) != {"at", "sha"}:
        return False
    sha = value["sha"]
    if not isinstance(sha, str) or re.fullmatch(r"[0-9a-f]{64}", sha) is None:
        return False
    return _iso_timestamp(value["at"])


def legacy_approval(value):
    """The pre-lock `{ at }` stamp: readable, but it approves nothing."""
    return isinstance(value, dict) and set(value) == {"at"} and _iso_timestamp(value["at"])


def structural(root, cfg, nodes):
    found = []
    for proposal in _md(os.path.join(root, "principles", "proposed")):
        where = rel(root, proposal)
        try:
            data, _ = parse(proposal)
        except FrontmatterError as exc:
            found.append(Finding("proposal-invalid", "error", str(exc), where))
            continue
        if not (isinstance(data.get("id"), str) and data["id"].startswith("principle:")):
            found.append(Finding("proposal-invalid", "error",
                                 'id must be "principle:<slug>"', where))
        if not isinstance(data.get("title"), str) or not data["title"].strip():
            found.append(Finding("proposal-invalid", "error", "title is required", where))
        replaces = data.get("replaces")
        if replaces is not None:
            if not isinstance(replaces, str) or not os.path.isfile(
                    os.path.join(root, replaces)):
                found.append(Finding("proposal-invalid", "error",
                                     "replaces must name an existing principle file",
                                     where))
        found.append(Finding("principle-proposed", "info",
                             "awaiting human promotion into principles/", where))
    for node in nodes.values():
        if "approval" in node.data and not valid_approval(node.data.get("approval")):
            if legacy_approval(node.data.get("approval")):
                found.append(Finding("approval-legacy", "warn",
                                     "approval has no sha; re-approve to lock the prose",
                                     node.path, node.id))
            else:
                found.append(Finding("bad-frontmatter", "error",
                                     "approval must be { at = <ISO-8601 timestamp>, "
                                     "sha = <64 hex> }", node.path, node.id))
        if node.kind == "design":
            state = node.data.get("state", "current")
            if state not in DESIGN_STATES:
                found.append(Finding("bad-status", "error", "unknown design state %r" % state,
                                     node.path, node.id))
            if state == "retired":
                found.append(Finding("design-retired", "warn",
                                     "retired: delete it, git keeps the record",
                                     node.path, node.id))
            scope = node.data.get("scope")
            if not scope or not isinstance(scope, list):
                found.append(Finding("design-unscoped", "error",
                                     "no scope: drift cannot be detected", node.path, node.id))
            for entry in scope or []:
                if not isinstance(entry, str):
                    continue
                name, _, _ = resolve(root, cfg, entry)
                if name is None:
                    found.append(Finding("scope-repo-unknown", "error",
                                         "scope %r names no repo in flow.toml" % entry,
                                         node.path, node.id))
            if not node.data.get("principles"):
                found.append(Finding("principle-unpinned", "warn",
                                     "design pins no principle", node.path, node.id))
            pins(root, nodes, found, node)
            claims = node.data.get("claims")
            if claims is not None and not isinstance(claims, list):
                found.append(Finding("bad-frontmatter", "error",
                                     "claims must be an array of tables", node.path, node.id))
                claims = None
            if not claims:
                found.append(Finding("design-claimless", "error",
                                     "no claims: the design asserts nothing checkable",
                                     node.path, node.id))
            seen = set()
            for claim in claims or []:
                if not isinstance(claim, dict):
                    found.append(Finding("bad-frontmatter", "error", "claim must be a table",
                                         node.path, node.id))
                    continue
                cid = claim.get("id")
                if not isinstance(cid, str) or not cid:
                    found.append(Finding("claim-uncheckable", "error",
                                         "claim has no id", node.path, node.id))
                    continue
                if cid in seen:
                    found.append(Finding("duplicate-claim", "error",
                                         "claim id %s repeats in this design" % cid,
                                         node.path, node.id))
                seen.add(cid)
                check = claim.get("check") or {}
                kind = check.get("kind") if isinstance(check, dict) else None
                if kind not in CHECK_KINDS:
                    found.append(Finding("claim-uncheckable", "error",
                                         "claim %s has no known check kind" % cid,
                                         node.path, node.id))
                    continue
                path = check.get("path")
                if kind in ("grep", "file") and not (isinstance(path, str) and path):
                    found.append(Finding("claim-uncheckable", "error",
                                         "claim %s needs a non-empty path" % cid,
                                         node.path, node.id))
                if isinstance(path, str) and path and resolve(root, cfg, path)[0] is None:
                    found.append(Finding("scope-repo-unknown", "error",
                                         "claim %s path %r names no repo" % (cid, path),
                                         node.path, node.id))
                if kind == "grep":
                    if not check.get("pattern"):
                        found.append(Finding("claim-uncheckable", "error",
                                             "claim %s has no pattern" % cid,
                                             node.path, node.id))
                    else:
                        try:
                            re.compile(check["pattern"])
                        except re.error as exc:
                            found.append(Finding("claim-uncheckable", "error",
                                                 "claim %s pattern: %s" % (cid, exc),
                                                 node.path, node.id))
                    if check.get("expect", "present") not in EXPECTS:
                        found.append(Finding("claim-uncheckable", "error",
                                             "claim %s expect must be present or absent" % cid,
                                             node.path, node.id))
                if kind == "judgement" and not check.get("evidence"):
                    found.append(Finding("claim-unproven", "warn",
                                         "claim %s is judgement with no evidence" % cid,
                                         node.path, node.id))
                if kind == "cmd":
                    run = check.get("run")
                    allowed = (cfg.get("claims") or {}).get("cmd_allow") or []
                    if not (isinstance(run, str) and run.strip()):
                        found.append(Finding("claim-uncheckable", "error",
                                             "claim %s has no run" % cid, node.path, node.id))
                    elif not cmd_allowed(run, allowed):
                        found.append(Finding(
                            "claim-unallowed", "error",
                            "claim %s runs %r, not under [claims] cmd_allow"
                            % (cid, run), node.path, node.id))
                if kind == "cmd" and check.get("repo") and resolve(
                        root, cfg, "%s:x" % check["repo"])[0] is None:
                    found.append(Finding("scope-repo-unknown", "error",
                                         "claim %s repo %r is not in flow.toml"
                                         % (cid, check["repo"]), node.path, node.id))
            verified = node.data.get("verified")
            if verified is not None and not isinstance(verified, dict):
                found.append(Finding("bad-frontmatter", "error",
                                     "verified must be a table", node.path, node.id))
        if node.kind == "decision":
            pins(root, nodes, found, node)
            if node.legacy:
                refs_ = justified(node)
                if not refs_:
                    found.append(Finding("decision-no-claim", "error",
                                         "names no claim or design it justifies: ceremony",
                                         node.path, node.id))
                for ref in refs_:
                    design_id, _, claim_id = ref.partition("#")
                    design = nodes.get(design_id)
                    if design is None or design.kind != "design":
                        found.append(Finding("decision-dangling", "error",
                                             "%s justifies missing %s" % (node.id, design_id),
                                             node.path, node.id))
                        continue
                    if claim_id and claim_id not in [c.get("id") for c in claim_list(design)]:
                        found.append(Finding("decision-dangling", "error",
                                             "%s justifies %s, which %s does not declare"
                                             % (node.id, ref, design_id),
                                             node.path, node.id))
            else:
                raw = node.data.get("justifies")
                if raw is not None and not (
                        isinstance(raw, list)
                        and all(isinstance(item, str) for item in raw)):
                    found.append(Finding("bad-frontmatter", "error",
                                         "justifies must be a list of claim ids",
                                         node.path, node.id))
                owner = decision_design_id(node.path)
                design = nodes.get(owner) if owner else None
                if design is None or design.kind != "design":
                    found.append(Finding("decision-dangling", "error",
                                         "%s has no design at %s" % (node.id, owner or "?"),
                                         node.path, node.id))
                else:
                    declared = [c.get("id") for c in claim_list(design)]
                    for claim_id in justified(node):
                        if claim_id not in declared:
                            found.append(Finding(
                                "decision-dangling", "error",
                                "%s justifies %s, which %s does not declare"
                                % (node.id, claim_id, owner), node.path, node.id))
            if node.data.get("status") not in DECISION_STATUSES:
                found.append(Finding("bad-status", "error", "unknown decision status %r"
                                     % node.data.get("status"), node.path, node.id))
        if node.kind == "feature":
            pins(root, nodes, found, node)
            lands_ = node.data.get("lands")
            files_ = lands_.get("files") if isinstance(lands_, dict) else None
            if not node.data.get("targets") and not files_:
                found.append(Finding("feature-no-target", "error",
                                     "no design target and no landed files",
                                     node.path, node.id))
            dangling(nodes, found, node, "design", "targets", "dangling-ref")
            if node.data.get("status") not in FEATURE_STATUSES:
                found.append(Finding("bad-status", "error", "unknown feature status",
                                     node.path, node.id))
            lands = node.data.get("lands")
            if lands is not None and not isinstance(lands, dict):
                found.append(Finding("bad-frontmatter", "error", "lands must be a table",
                                     node.path, node.id))
            elif isinstance(lands, dict):
                for key in ("claims", "decisions", "files"):
                    value = lands.get(key)
                    if value is not None and not (
                            isinstance(value, list)
                            and all(isinstance(item, str) for item in value)):
                        found.append(Finding("bad-frontmatter", "error",
                                             "lands.%s must be a list of strings" % key,
                                             node.path, node.id))
        if node.kind == "idea":
            if node.data.get("status") not in IDEA_STATUSES:
                found.append(Finding("bad-status", "error", "unknown idea status %r"
                                     % node.data.get("status"), node.path, node.id))
            step = node.data.get("next")
            if step is not None and step not in IDEA_NEXT:
                found.append(Finding("bad-status", "error", "unknown next step %r" % step,
                                     node.path, node.id))
            expires = node.data.get("expires")
            if expires is not None and not (isinstance(expires, str) and re.fullmatch(
                    r"\d{4}-\d{2}-\d{2}", expires)):
                found.append(Finding("bad-frontmatter", "error",
                                     "expires must be YYYY-MM-DD", node.path, node.id))
            becomes = node.data.get("becomes")
            if becomes is not None and not (isinstance(becomes, list) and all(
                    isinstance(item, str) for item in becomes)):
                found.append(Finding("bad-frontmatter", "error",
                                     "becomes must be a list of ids", node.path, node.id))
                becomes = None
            for ref in becomes or []:
                if ref not in nodes:
                    found.append(Finding("dangling-ref", "error",
                                         "%s would become missing %s" % (node.id, ref),
                                         node.path, node.id))
            if not section(node.body, "Question"):
                found.append(Finding("idea-unfalsifiable", "error",
                                     "no `## Question` section", node.path, node.id))
            if not section(node.body, "What would kill it"):
                found.append(Finding("idea-unfalsifiable", "error",
                                     "no `## What would kill it`: the idea cannot lose",
                                     node.path, node.id))
            if node.data.get("status") == "answered":
                found.append(Finding("idea-prunable", "warn",
                                     "answered: delete it, git keeps the record",
                                     node.path, node.id))
        if node.kind == "task":
            owner = task_feature_id(node.path)
            feature = nodes.get(owner) if owner else None
            if feature is None or feature.kind != "feature":
                found.append(Finding("missing-ref", "error",
                                     "task is not under a feature's tasks directory",
                                     node.path, node.id))
            if not node.legacy:
                verify = node.data.get("verify")
                if not (isinstance(verify, str) and verify.strip()):
                    found.append(Finding("task-no-verify", "warn",
                                         "no verify command in frontmatter",
                                         node.path, node.id))
            status = node.data.get("status")
            if status is not None and status not in TASK_STATUSES:
                found.append(Finding("bad-status", "error", "unknown task status %r"
                                     % status, node.path, node.id))
            blocked = node.data.get("blocked_by")
            if blocked is not None:
                if not (isinstance(blocked, list) and all(
                        isinstance(ref, str) and ref for ref in blocked)):
                    found.append(Finding("bad-frontmatter", "error",
                                         "blocked_by must be a list of strings",
                                         node.path, node.id))
                else:
                    dangling(nodes, found, node, "task", "blocked_by", "dangling-ref")
    for cycle in blocker_cycles(nodes):
        head = nodes[cycle[0]]
        found.append(Finding("blocker-cycle", "error",
                             "blocked_by cycle: %s" % " -> ".join(cycle + [cycle[0]]),
                             head.path, head.id))
    return found


def cmd_allowed(run, allowed):
    """A claim may run only a command whose prefix the tree allows."""
    return any(isinstance(prefix, str) and prefix
               and (run == prefix or run.startswith(prefix + " "))
               for prefix in allowed)


def run_check(root, cfg, check):
    kind = check.get("kind")
    if kind == "grep":
        pattern = check["pattern"]
        expect = check.get("expect", "present")
        paths = expand(root, cfg, check["path"])
        if not paths:
            return False, "no file matches %s" % check["path"]
        hit = any(re.search(pattern, read(p), re.MULTILINE) for p in paths)
        return (hit if expect == "present" else not hit), \
            "%s %s in %s" % (pattern, expect, check["path"])
    if kind == "file":
        return bool(expand(root, cfg, check["path"])), "exists %s" % check["path"]
    if kind == "cmd":
        cwd = root
        if check.get("repo"):
            _, repo, _ = resolve(root, cfg, "%s:x" % check["repo"])
            if repo is None:
                raise CheckError("repo %r is not in flow.toml" % check["repo"])
            cwd = repo
        if not cmd_allowed(check["run"], (cfg.get("claims") or {}).get("cmd_allow") or []):
            raise CheckError("command is not under [claims] cmd_allow: %r" % check["run"])
        timeout = float((cfg.get("claims") or {}).get("cmd_timeout", 120))
        try:
            proc = subprocess.run(shlex.split(check["run"]), cwd=cwd,
                                  capture_output=True, text=True, timeout=timeout)
        except subprocess.TimeoutExpired:
            # A claim that hangs must not hang the commit that runs it.
            return False, "timed out after %gs: %s" % (timeout, check["run"])
        return proc.returncode == 0, "exit %d: %s" % (proc.returncode, check["run"])
    if kind == "judgement":
        return bool(check.get("evidence")), "judgement: %s" % str(check.get("evidence"))[:60]
    raise CheckError("unknown check kind %r" % kind)


def verify(root, cfg, nodes):
    """[(design, claim id, True|False|None, detail)]; None means the check itself broke."""
    results = []
    for node in nodes.values():
        if node.kind != "design":
            continue
        for claim in claim_list(node):
            cid = claim.get("id", "?")
            try:
                ok, detail = run_check(root, cfg, claim.get("check") or {})
            except (CheckError, OSError, subprocess.SubprocessError, ValueError, KeyError,
                    IndexError, re.error) as exc:
                ok, detail = None, "check raised: %s" % exc
            results.append((node, cid, ok, detail))
    return results


def state_path(root, path):
    real = os.path.realpath(path)
    for directory in STATE_DIRS:
        base = os.path.realpath(os.path.join(root, directory))
        try:
            if os.path.commonpath([real, base]) == base:
                return True
        except ValueError:
            continue
    return False


def changed_since(root, cfg, design, found):
    """(verified commits, files that moved in scope since each repo's commit)."""
    commits = (design.data.get("verified") or {}).get("commits") or {}
    changed = []
    for entry in design.data.get("scope") or []:
        if not isinstance(entry, str):
            continue
        name, repo, pattern = resolve(root, cfg, entry)
        if repo is None or not pattern:
            continue
        commit = commits.get(name)
        if not commit:
            found.append(Finding("repo-unverified", "warn",
                                 "no verified commit for %s" % name, design.path, design.id))
            continue
        if not commit_exists(repo, str(commit)):
            found.append(Finding("verified-commit-unknown", "error",
                                 "%s@%s does not exist: history moved under the design"
                                 % (name, commit), design.path, design.id))
            continue
        tracked = git(repo, "diff", "--name-only", str(commit), "--", pattern) or ""
        untracked = git(repo, "ls-files", "--others", "--exclude-standard", "--", pattern) or ""
        top = toplevel(repo)
        for name_in_diff in set((tracked + "\n" + untracked).splitlines()):
            if not name_in_diff or not matches(pattern, name_in_diff):
                continue
            path = os.path.join(top, name_in_diff)
            if os.path.realpath(repo) == os.path.realpath(root) and state_path(root, path):
                continue
            changed.append(path)
    return commits, sorted(set(changed))


def claimed(root, cfg, design):
    paths = set()
    for claim in claim_list(design):
        entry = (claim.get("check") or {}).get("path")
        if isinstance(entry, str) and entry:
            paths.update(os.path.realpath(p) for p in expand(root, cfg, entry))
    return paths


def landed(root, cfg, nodes, feature, results):
    """(status, reason): (True|False, str). One predicate for gate and prune."""
    lands = feature.data.get("lands")
    if not isinstance(lands, dict):
        return False, "no `lands` entry"
    claim_refs = [c for c in lands.get("claims") or [] if isinstance(c, str)]
    decisions = [d for d in lands.get("decisions") or [] if isinstance(d, str)]
    files = [f for f in lands.get("files") or [] if isinstance(f, str)]
    if not claim_refs and not decisions and not files:
        return False, "empty `lands` entry"
    for entry in files:
        if not expand(root, cfg, entry):
            return False, "%s does not exist" % entry
    targets = feature.data.get("targets") or []
    for ref in claim_refs:
        target, _, cid = ref.partition("#")
        node = nodes.get(target)
        ids = [c.get("id") for c in claim_list(node)] if node else []
        if not cid or cid not in ids:
            return False, "%s does not declare %s" % (target, ref)
        if results.get((target, cid)) is not True:
            return False, "%s#%s does not hold" % (target, cid)
    for decision_id in decisions:
        node = nodes.get(decision_id)
        if node is None or node.kind != "decision":
            return False, "%s is not in the tree" % decision_id
        # A decision's owning design is its directory, not a `design:` prefix.
        owner = decision_design_id(node.path)
        if node.legacy:
            owner = next((ref.partition("#")[0] for ref in justified(node)), None)
        if not owner or owner not in targets:
            return False, "%s justifies no claim in a target design" % decision_id
    return True, ""


def feature_node(nodes, key):
    """A feature by `feature:<slug>` or a bare slug, or None."""
    target = key if key.startswith("feature:") else "feature:" + key
    node = nodes.get(target)
    return node if node is not None and node.kind == "feature" else None


def prune(root, cfg, nodes, feature):
    """Delete exactly a committed done or abandoned feature's directory; return it."""
    status = feature.data.get("status")
    if status not in ("done", "abandoned"):
        raise CheckError("%s is %s, not done or abandoned"
                         % (feature.id, status or "unknown"))
    path = os.path.dirname(feature.path)
    directory = os.path.realpath(path)
    base = os.path.realpath(os.path.join(root, "features"))
    slug = feature.id.partition(":")[2]
    if os.path.islink(path):
        raise CheckError("refusing to prune %s: %s is a symlink"
                         % (feature.id, rel(root, path)))
    if os.path.dirname(directory) != base or os.path.basename(directory) != slug:
        raise CheckError("refusing to prune %s: not the directory features/%s under %s"
                         % (feature.id, slug, base))
    if status == "done":
        results = {(node.id, cid): ok for node, cid, ok, _ in verify(root, cfg, nodes)}
        ok, reason = landed(root, cfg, nodes, feature, results)
        if not ok:
            raise CheckError("%s is not prunable: %s" % (feature.id, reason))
    # Deleting the directory deletes whatever it held that git never recorded.
    dirty = git(root, "status", "--porcelain", "--", os.path.relpath(path, root))
    if dirty is None:
        raise CheckError("refusing to prune %s: %s is not a git checkout"
                         % (feature.id, root))
    if dirty:
        raise CheckError("refusing to prune %s: uncommitted changes: %s"
                         % (feature.id, "; ".join(dirty.splitlines()[:5])))
    remaining = {key: node for key, node in nodes.items()
                 if not os.path.realpath(node.path).startswith(directory + os.sep)}
    broken = [item for item in structural(root, cfg, remaining) if item.level == "error"]
    if broken:
        raise CheckError("refusing to prune %s: %s" % (feature.id, "; ".join(
            "%s: %s" % (item.code, item.message) for item in broken[:3])))
    try:
        shutil.rmtree(directory)
    except OSError as exc:
        raise CheckError("cannot prune %s: %s" % (feature.id, exc))
    return directory


def dream(root, cfg, nodes):
    found = structural(root, cfg, nodes)
    claims = verify(root, cfg, nodes)
    results = {(node.id, cid): ok for node, cid, ok, _ in claims}

    for node, cid, ok, detail in claims:
        if ok is None:
            found.append(Finding("claim-error", "error", "claim %s: %s" % (cid, detail),
                                 node.path, node.id))
        elif not ok:
            # State may lead code only while someone is building it: a failing
            # claim is pending while an unfinished feature targets the design.
            if targeting(nodes, node.id):
                found.append(Finding("claim-pending", "warn",
                                     "claim %s pending (%s is being built): %s"
                                     % (cid, node.id, detail), node.path, node.id))
            else:
                found.append(Finding("claim-false", "error",
                                     "claim %s false: %s" % (cid, detail),
                                     node.path, node.id))

    for design in [n for n in nodes.values() if n.kind == "design"]:
        commits, changed = changed_since(root, cfg, design, found)
        if not commits:
            found.append(Finding("design-unverified", "warn",
                                 "no verified commit: drift cannot be computed",
                                 design.path, design.id))
        elif changed:
            found.append(Finding(
                "scope-drift", "error",
                "%d file(s) moved since verification; projection not re-verified"
                % len(changed), design.path, design.id))
        covered = claimed(root, cfg, design)
        uncovered = [p for p in changed if os.path.realpath(p) not in covered]
        for path in uncovered[:5]:
            found.append(Finding("uncovered-change", "warn",
                                 "%s moved but no claim watches it" % rel(root, path),
                                 design.path, design.id))
        verified = design.data.get("verified") or {}
        stale = int((cfg.get("dream") or {}).get("stale_days", 30))
        at = str(verified.get("at", ""))
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", at):
            age = (datetime.date.today() - datetime.date.fromisoformat(at)).days
            if age > stale:
                found.append(Finding("design-stale", "warn",
                                     "not verified in %d days" % age, design.path, design.id))

    for feature in [n for n in nodes.values() if n.kind == "feature"]:
        if feature.data.get("status") == "abandoned":
            found.append(Finding("feature-prunable", "warn",
                                 "abandoned: prune it, git keeps the record",
                                 feature.path, feature.id))
            continue
        if feature.data.get("status") != "done":
            continue
        ok, reason = landed(root, cfg, nodes, feature, results)
        if not ok:
            found.append(Finding("feature-done-unlanded", "error",
                                 "%s is done but %s" % (feature.id, reason),
                                 feature.path, feature.id))
        else:
            found.append(Finding("feature-prunable", "warn",
                                 "done and landed: prune it, git keeps the record",
                                 feature.path, feature.id))

    stale_days = int((cfg.get("dream") or {}).get("stale_days", 30))
    today = datetime.date.today().isoformat()
    for idea in [n for n in nodes.values() if n.kind == "idea"]:
        age = design_age_hours(root, idea.path)
        if age is not None and age > stale_days * 24:
            found.append(Finding("idea-stale", "warn",
                                 "untouched for %d days" % int(age / 24),
                                 idea.path, idea.id))
        expires = idea.data.get("expires")
        if isinstance(expires, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", expires) \
                and expires < today:
            found.append(Finding("idea-expired", "warn",
                                 "timebox ended %s" % expires, idea.path, idea.id))

    pinned = {ref for node in nodes.values() for ref in (node.data.get("principles") or {})}
    for principle in [n for n in nodes.values() if n.kind == "principle"]:
        if principle.id not in pinned:
            found.append(Finding("principle-orphan", "warn", "%s drives nothing" % principle.id,
                                 principle.path, principle.id))
    return found, claims


def counts(found):
    table = {}
    for item in found:
        table[item.code] = table.get(item.code, 0) + 1
    return dict(sorted(table.items()))


def print_findings(found):
    for item in sorted(found, key=lambda f: f.code):
        print("%-5s %-22s %s  [%s]" % (item.level, item.code, item.message,
                                       item.node or item.path))


def state_file(path):
    """The JSON file beside a node that holds only what the tools write."""
    directory = os.path.dirname(path)
    name = os.path.basename(path)
    if name in NODE_FILES:
        return os.path.join(directory, "state.json")
    return os.path.join(directory, os.path.splitext(name)[0] + ".json")


def read_state(path, root=None):
    """(state dict, findings) from the node's JSON file; missing means empty."""
    target = state_file(path)
    try:
        with open(target, encoding="utf-8") as handle:
            data = json.load(handle)
    except FileNotFoundError:
        return {}, []
    except (OSError, ValueError) as exc:
        where = rel(root, target) if root else target
        return {}, [Finding("bad-state", "error", "%s: %s" % (target, exc), where)]
    if not isinstance(data, dict):
        where = rel(root, target) if root else target
        return {}, [Finding("bad-state", "error",
                            "%s: state must be a JSON object" % target, where)]
    return data, []


def approval_sha(feature_path):
    """sha256 over `feature.md` and every `tasks/**/*.md`, path then bytes."""
    directory = os.path.dirname(feature_path)
    files = [os.path.join(directory, "feature.md")]
    tasks = os.path.join(directory, "tasks")
    for base, dirs, names in os.walk(tasks):
        dirs.sort()
        for name in sorted(names):
            if name.endswith(".md") and not name.startswith("."):
                files.append(os.path.join(base, name))
    paths = sorted({os.path.relpath(path, directory).replace(os.sep, "/")
                    for path in files if os.path.isfile(path)})
    digest = hashlib.sha256()
    for path in paths:
        digest.update(path.encode("utf-8") + b"\0")
        with open(os.path.join(directory, path), "rb") as handle:
            digest.update(handle.read())
    return digest.hexdigest()


def write_state(path, values):
    """Load the whole JSON file, set keys, dump the whole file, atomic rename."""
    target = state_file(path)
    try:
        with open(target, encoding="utf-8") as handle:
            data = json.load(handle)
    except FileNotFoundError:
        data = {}
    except (OSError, ValueError) as exc:
        raise FrontmatterError("%s: %s" % (target, exc))
    if not isinstance(data, dict):
        raise FrontmatterError("%s: state must be a JSON object" % target)
    data.update(values)
    directory = os.path.dirname(target)
    os.makedirs(directory, exist_ok=True)
    handle, temp = tempfile.mkstemp(dir=directory, prefix=".flow-")
    with os.fdopen(handle, "w", encoding="utf-8") as out:
        json.dump(data, out, indent=2, sort_keys=True)
        out.write("\n")
    os.replace(temp, target)
    return True


def parse_lines(lines):
    if not lines or lines[0].strip() != FENCE:
        raise FrontmatterError("missing %s fence on line 1" % FENCE)
    end = fence_end(lines)
    if end is None:
        raise FrontmatterError("unterminated %s fence" % FENCE)
    try:
        return tomllib.loads("\n".join(lines[1:end])), end
    except tomllib.TOMLDecodeError as exc:
        raise FrontmatterError(str(exc))


def stamp(root, cfg, nodes, claims, found):
    """Stamp only a design whose claims all hold, whose scope resolves, and whose
    tree has no error-level finding."""
    blocking = [item for item in found
                if item.level == "error" and item.code != "scope-drift"]
    if blocking:
        return [], ["refused: %s" % ", ".join(sorted({item.code for item in blocking}))]
    per_design, why = {}, []
    for node, cid, ok, detail in claims:
        per_design.setdefault(node.id, []).append((cid, ok, detail))
    today = datetime.date.today().isoformat()
    stamped = []
    for node in nodes.values():
        results = per_design.get(node.id)
        if node.kind != "design" or not results:
            continue
        if not all(ok is True for _, ok, _ in results):
            continue
        commits, missing, dirty = {}, [], []
        for entry in node.data.get("scope") or []:
            name, repo, _ = resolve(root, cfg, entry)
            head = git(repo, "rev-parse", "HEAD") if repo else None
            if not name or not head:
                missing.append(str(name or entry))
            elif git(repo, "status", "--porcelain"):
                # A stamp freezes a commit; uncommitted edits have no commit yet.
                dirty.append(str(name))
            else:
                commits[name] = head
        if missing:
            why.append("%s: unresolved scope repo(s) %s" % (node.id, ", ".join(missing)))
            continue
        if dirty:
            why.append("%s: uncommitted changes in %s; not stamped"
                       % (node.id, ", ".join(dirty)))
            continue
        try:
            write_state(node.path, {"verified": {"at": today, "commits": commits}})
        except (FrontmatterError, OSError) as exc:
            why.append("%s: %s" % (node.id, exc))
            continue
        stamped.append(node.id)
    return stamped, why


def main(argv=None):
    parser = argparse.ArgumentParser(prog="flow")
    parser.add_argument("--root", default=".")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("check").add_argument("--root", default=argparse.SUPPRESS)
    ver = sub.add_parser("verify")
    ver.add_argument("--root", default=argparse.SUPPRESS)
    ver.add_argument("--stamp", action="store_true")
    ver.add_argument("--paths", action="store_true",
                     help="with --stamp, print the state files written, one per line")
    drm = sub.add_parser("dream")
    drm.add_argument("--root", default=argparse.SUPPRESS)
    drm.add_argument("--message", action="store_true",
                     help="print the one-line commit subject that records this pass")
    prn = sub.add_parser("prune")
    prn.add_argument("--root", default=argparse.SUPPRESS)
    prn.add_argument("feature", help="feature:<slug> or a bare slug")
    sub.add_parser("status").add_argument("--root", default=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    requested = os.path.abspath(args.root)
    root, named = state_root(requested)
    if root is None:
        if named:
            print("flow: no state tree at %s, named by %s; no state tree was found here"
                  % (named, os.path.join(requested, "flow.toml")), file=sys.stderr)
        else:
            print("flow: no state tree at %s; looked for flow.toml, a registry directory "
                  "(principles, designs, features, ideas), or a sibling "
                  "checkout naming it as tool" % requested, file=sys.stderr)
        return 3

    cfg = config(root)
    nodes, parse_findings = load(root)
    designs = [n for n in nodes.values() if n.kind == "design"]

    if not designs and not (args.command == "verify" and args.stamp and args.paths):
        print("flow: no designs under %s" % root)

    if args.command == "check":
        found = parse_findings + structural(root, cfg, nodes)
        print_findings(found)
        print("\n%d findings, %d nodes" % (len(found), len(nodes)))
        return 1 if any(f.level == "error" for f in found) else 0

    if args.command == "verify":
        found = parse_findings + structural(root, cfg, nodes)
        claims = verify(root, cfg, nodes)
        quiet = args.stamp and args.paths
        if not quiet:
            for node, cid, ok, detail in claims:
                print("%-4s %-12s %s" % ("ok" if ok else "FAIL", cid, detail))
        if args.stamp:
            stamped, why = stamp(root, cfg, nodes, claims, found)
            for reason in why:
                print(reason, file=sys.stderr)
            if args.paths:
                for node_id in stamped:
                    node = nodes[node_id]
                    print(os.path.relpath(state_file(node.path), root))
            else:
                print("\nstamped: %s" % (", ".join(stamped) if stamped else "none"))
        return 0 if all(ok is True for _, _, ok, _ in claims) and not any(
            f.level == "error" for f in found) else 1

    if args.command == "dream":
        found, claims = dream(root, cfg, nodes)
        found = parse_findings + found
        print_findings(found)
        passed = sum(1 for _, _, ok, _ in claims if ok is True)
        print("\ndrift %d: %s" % (len(found), counts(found)))
        print("claims %d/%d hold" % (passed, len(claims)))
        if args.message:
            print("dream: %d findings, %d prunable, %d/%d claims hold"
                  % (len(found), counts(found).get("feature-prunable", 0), passed,
                     len(claims)))
        return 1 if any(f.level == "error" for f in found) else 0

    if args.command == "prune":
        feature = feature_node(nodes, args.feature)
        if feature is None:
            print("flow: no feature %r in %s" % (args.feature, root), file=sys.stderr)
            return 1
        try:
            directory = prune(root, cfg, nodes, feature)
        except CheckError as exc:
            print("flow: %s" % exc, file=sys.stderr)
            return 1
        print("pruned %s at %s" % (feature.id, rel(root, directory)))
        return 0

    if args.command == "status":
        for node in nodes.values():
            if node.kind == "design":
                verified = node.data.get("verified") or {}
                print("%-26s %2d claims  verified %-10s %s"
                      % (node.id, len(claim_list(node)), verified.get("at", "never"),
                         ", ".join("%s@%s" % (k, v) for k, v in
                                   (verified.get("commits") or {}).items())))
            if node.kind == "feature":
                print("%-26s %-6s -> %s" % (node.id, node.data.get("status"),
                                            ", ".join(node.data.get("targets") or [])))
            if node.kind == "idea":
                print("%-26s %-8s next %s" % (node.id, node.data.get("status"),
                                              node.data.get("next", "-")))
        return 0
    return 2


if __name__ == "__main__":
    sys.exit(main())
