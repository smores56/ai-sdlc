#!/usr/bin/env python3
"""File-based SDLC registry: markdown with TOML frontmatter, derived as a graph.

The prose files are the system of record; the graph is a pure value that a
renderer or a gate consumes without touching the registry. Reachability runs
against a throwaway SQLite database, so "which tasks block this one" and "is
this graph cyclic" are recursive CTEs instead of hand-rolled traversals.
"""

import hashlib
import os
import re
import sqlite3
import tempfile
import tomllib
from contextlib import contextmanager
from dataclasses import dataclass, replace

FENCE = "+++"
ERROR = "error"
WARNING = "warning"
BLOCKED_BY = "blocked_by"
BELONGS_TO = "belongs_to"
DECIDED_BY = "decided_by"
SUPERSEDES = "supersedes"
PINS = "pins"
EVIDENCE = "evidence"
DECISION = "decision"
ARTIFACT = "artifact"
DECISION_STATUSES = ("proposed", "accepted", "superseded", "deprecated")
# Only these can be out of step with the code; a superseded or deprecated record
# is a snapshot of why a choice was made, so its evidence is allowed to move.
ACTIVE_DECISION_STATUSES = ("proposed", "accepted")
# Evidence is pinned by the same address `blob_sha` computes for an invariant.
EVIDENCE_SHA = re.compile(r"[0-9a-f]{40}")
# Why a bare repo name did not resolve to one checkout.
REPO_PROBLEM = {
    "evidence-unavailable": "no directory",
    "evidence-ambiguous": "more than one directory",
}
# Kinds whose frontmatter carries a lifecycle status of their own.
STATUS_KINDS = ("feature", "task", DECISION)
# How a child edge reads in a finding; both target a feature.
PARENT_VERB = {BELONGS_TO: "belongs to", DECIDED_BY: "is decided by"}
INVARIANT_STATUS = "n/a"

SCHEMA = """
CREATE TABLE nodes (id TEXT PRIMARY KEY, kind TEXT NOT NULL, status TEXT NOT NULL);
CREATE TABLE edges (src TEXT NOT NULL, dst TEXT NOT NULL, kind TEXT NOT NULL);
"""

# Transitive closure over one edge kind, filled in by _closure; the anchor is
# the edge set, so (start, node) pairs are the dependencies only, never a node's
# own identity.
CLOSURE = """
WITH RECURSIVE closure(start, node) AS (
    SELECT src, dst FROM edges WHERE kind = '%(kind)s'
    UNION
    SELECT closure.start, edges.dst
      FROM closure JOIN edges ON edges.src = closure.node
     WHERE edges.kind = '%(kind)s'
)
SELECT start, node FROM closure
"""
# The closure is the only traversal the cycle check needs: two nodes sit in the
# same cycle exactly when each reaches the other, so the SCCs fall out of these
# rows without enumerating a single path.


@dataclass(frozen=True)
class Node:
    id: str
    kind: str
    title: str
    status: str
    path: str


@dataclass(frozen=True)
class Edge:
    src: str
    dst: str
    kind: str
    expect: str | None
    # What the pinned body hashed to when the graph was loaded; a renderer
    # compares it with `expect` instead of reading the registry itself.
    actual: str | None = None


@dataclass(frozen=True)
class Graph:
    root: str
    nodes: dict[str, Node]
    edges: tuple[Edge, ...]


@dataclass(frozen=True)
class Finding:
    code: str
    level: str
    message: str
    path: str


@dataclass(frozen=True)
class Scan:
    """What parsing produced, including the files it had to reject."""

    nodes: dict[str, Node]
    edges: tuple[Edge, ...]
    findings: tuple[Finding, ...]


class FrontmatterError(Exception):
    pass


def split_frontmatter(text):
    """Return (frontmatter table, body); raise FrontmatterError when unfenced."""
    lines = text.splitlines()
    if not lines or lines[0].strip() != FENCE:
        raise FrontmatterError("missing the %s fence on line 1" % FENCE)
    end = next((index for index in range(1, len(lines)) if lines[index].strip() == FENCE), None)
    if end is None:
        raise FrontmatterError("unterminated %s fence" % FENCE)
    try:
        data = tomllib.loads("\n".join(lines[1:end]))
    except tomllib.TOMLDecodeError as exc:
        raise FrontmatterError(str(exc))
    return data, "\n".join(lines[end + 1:]).strip("\n")


def _names(directory):
    """Entry names in a directory, empty when it is missing or is not a directory."""
    try:
        return sorted(name for name in os.listdir(directory) if not name.startswith("."))
    except (FileNotFoundError, NotADirectoryError):
        return []


def sources(root):
    """Every file the layout claims, as (kind, absolute path), in a stable order."""
    found = []
    features = os.path.join(root, "features")
    for slug in _names(features):
        found.append(("feature", os.path.join(features, slug, "feature.md")))
        tasks = os.path.join(features, slug, "tasks")
        found.extend(("task", os.path.join(tasks, name)) for name in _names(tasks) if name.endswith(".md"))
    invariants = os.path.join(root, "invariants")
    found.extend(
        ("invariant", os.path.join(invariants, name))
        for name in _names(invariants)
        if name.endswith(".md")
    )
    decisions = os.path.join(root, "decisions")
    found.extend(
        (DECISION, os.path.join(decisions, name))
        for name in _names(decisions)
        if name.endswith(".md")
    )
    return [(kind, path) for kind, path in found if os.path.isfile(path)]


def scopes(root):
    """Decision id -> the `repo:glob` scope entries it declares.

    Scope is blast-radius metadata for `why`, never a gate, so it is not part of
    the node model: the graph reports nodes and edges, and this reads the field
    a human asked about. A file whose scope does not parse contributes nothing
    here; `check` already reported that as bad-frontmatter.
    """
    declared = {}
    for kind, source in sources(root):
        if kind != DECISION:
            continue
        try:
            with open(source, encoding="utf-8") as handle:
                data, _ = split_frontmatter(handle.read())
        except (OSError, UnicodeDecodeError, FrontmatterError):
            continue
        if not _text(data.get("id")):
            continue
        globs = data.get("scope", [])
        if _scope_problem(globs) is None:
            declared[data["id"]] = tuple(globs)
    return declared


def _text(value):
    return isinstance(value, str) and bool(value.strip())


def _strings(value):
    """A usable list of id references; anything else yields nothing."""
    return [item for item in value if _text(item)] if isinstance(value, list) else []


def _scope_problem(value):
    """Why a `scope` value is unusable, or None; §4.1 makes it a list of globs."""
    if not isinstance(value, list):
        return "scope must be a list of `repo:glob` strings"
    for index, entry in enumerate(value):
        if not _text(entry):
            return "scope[%d] must be a non-empty string" % index
    return None


def _glob_matches(pattern, path):
    """Whether `path` matches a scope glob, where `**` crosses a slash and `*` does not.

    Scope names a blast radius, so a single star stays inside one directory:
    `sdlc/*` is the files directly under `sdlc/`, `sdlc/**` is the subtree.
    """
    out = []
    index = 0
    while index < len(pattern):
        if pattern.startswith("**/", index):
            # Zero directories too: `sdlc/**/x.py` names `sdlc/x.py`.
            out.append("(?:.*/)?")
            index += 3
        elif pattern.startswith("**", index):
            out.append(".*")
            index += 2
        elif pattern[index] == "*":
            out.append("[^/]*")
            index += 1
        elif pattern[index] == "?":
            out.append("[^/]")
            index += 1
        else:
            out.append(re.escape(pattern[index]))
            index += 1
    return re.fullmatch("".join(out), path) is not None


def scope_matches(scope, repo, path):
    """Whether one `repo:glob` entry names `repo` and `path`.

    A bare glob with no colon is registry-relative, which is how a decision
    about the registry itself states its blast radius.
    """
    scope_repo, separator, glob = scope.partition(":")
    if not separator or not glob:
        scope_repo, glob = None, scope
    return scope_repo == repo and _glob_matches(glob, path)


def _artifact_id(repo, path):
    """The synthesized node one evidence entry targets; `registry` means root-relative."""
    return "%s:%s:%s" % (ARTIFACT, repo or "registry", path)


def _artifact_target(artifact):
    """(repo, path) for an artifact id, with None for a registry-relative path."""
    _, _, rest = artifact.partition(":")
    repo, _, path = rest.partition(":")
    return (None if repo == "registry" else repo), path


def _evidence_entry(entry):
    """One evidence table as (repo, path, sha), or the reason it was rejected."""
    if not isinstance(entry, dict):
        return "must be a table with path and sha"
    repo = entry.get("repo")
    if repo is not None and not _text(repo):
        return "repo must be a non-empty string when present"
    path = entry.get("path")
    if not _text(path):
        return "path must be a non-empty string"
    if os.path.isabs(path) or ".." in path.split("/"):
        return "path must be relative and must not contain .."
    sha = entry.get("sha")
    if not isinstance(sha, str) or not EVIDENCE_SHA.fullmatch(sha):
        return "sha must be 40 lowercase hex characters"
    return (repo, path, sha)


def _evidence(data):
    """The usable evidence entries, plus one message per rejected table."""
    if "evidence" not in data:
        return [], []
    raw = data["evidence"]
    if not isinstance(raw, list):
        return [], ["evidence must be a list of tables"]
    usable, problems = [], []
    for index, entry in enumerate(raw):
        parsed = _evidence_entry(entry)
        if isinstance(parsed, str):
            problems.append("evidence[%d] %s" % (index, parsed))
        else:
            usable.append(parsed)
    return usable, problems


def _node(kind, data, path):
    """Build a node from one frontmatter table, plus every problem in that table.

    Only a missing id, title, status, or wrong-shaped table keeps the node from
    existing. A bad entry inside `blocked_by` is reported by index while the
    entries that do name an id still become edges. A decision whose status is
    outside the enum, or whose id does not name its own file, is still a node:
    the finding, not the parse, is what has to change.
    """
    fatal = []
    if not _text(data.get("id")):
        fatal.append("id must be a non-empty string")
    if not _text(data.get("title")):
        fatal.append("title must be a non-empty string")
    if kind in STATUS_KINDS and not _text(data.get("status")):
        fatal.append("status must be a non-empty string")
    if kind in ("task", DECISION) and "feature" in data and not _text(data.get("feature")):
        fatal.append("feature must be a non-empty string")
    if kind == "task" and "blocked_by" in data and not isinstance(data.get("blocked_by"), list):
        fatal.append("blocked_by must be a list of ids")
    if kind == DECISION and "supersedes" in data and not isinstance(data.get("supersedes"), list):
        fatal.append("supersedes must be a list of ids")
    if kind in ("feature", DECISION) and "invariants" in data and not isinstance(
        data.get("invariants"), dict
    ):
        fatal.append("invariants must be a table of id = sha")
    if kind == DECISION and "evidence" in data and not isinstance(data.get("evidence"), list):
        fatal.append("evidence must be a list of tables")
    if kind == DECISION and "scope" in data:
        problem = _scope_problem(data["scope"])
        if problem:
            fatal.append(problem)
    problems = [("bad-frontmatter", message) for message in fatal]
    if kind == "task" and isinstance(data.get("blocked_by"), list):
        problems.extend(
            ("bad-frontmatter", "blocked_by[%d] must be a non-empty string" % index)
            for index, entry in enumerate(data["blocked_by"])
            if not _text(entry)
        )
    if kind == DECISION:
        problems.extend(("bad-evidence", problem) for problem in _evidence(data)[1])
    if fatal:
        return None, problems
    status = data["status"] if kind in STATUS_KINDS else INVARIANT_STATUS
    if kind == DECISION:
        if status not in DECISION_STATUSES:
            problems.append(
                (
                    "bad-decision-status",
                    "status %r is not one of %s" % (status, ", ".join(DECISION_STATUSES)),
                )
            )
        slug = os.path.basename(path)[: -len(".md")]
        if data["id"] != "%s:%s" % (DECISION, slug):
            problems.append(
                ("bad-frontmatter", "id must be %s:%s, matching the filename" % (DECISION, slug))
            )
    return Node(data["id"], kind, data["title"], status, path), problems


def _edges(node, data):
    """The edges one node declares: parents, blockers, decisions, pins, evidence."""
    edges = []
    if node.kind == "task":
        if _text(data.get("feature")):
            edges.append(Edge(node.id, data["feature"], BELONGS_TO, None))
        edges.extend(Edge(node.id, ref, BLOCKED_BY, None) for ref in _strings(data.get("blocked_by")))
    if node.kind == DECISION:
        if _text(data.get("feature")):
            edges.append(Edge(node.id, data["feature"], DECIDED_BY, None))
        edges.extend(Edge(node.id, ref, SUPERSEDES, None) for ref in _strings(data.get("supersedes")))
        # Only entries that survived _evidence name a file; the rest are findings.
        edges.extend(
            Edge(node.id, _artifact_id(repo, path), EVIDENCE, sha)
            for repo, path, sha in _evidence(data)[0]
        )
    if node.kind in ("feature", DECISION):
        for ref, sha in (data.get("invariants") or {}).items():
            edges.append(Edge(node.id, ref, PINS, sha if _text(sha) else None))
    return edges


def scan(root):
    """Parse the registry, collecting structural findings instead of raising."""
    nodes = {}
    edges = []
    findings = []

    def report(code, level, message, path):
        findings.append(Finding(code, level, message, path))

    for kind, source in sources(root):
        path = os.path.relpath(source, root)
        try:
            with open(source, encoding="utf-8") as handle:
                data, _ = split_frontmatter(handle.read())
        except (OSError, UnicodeDecodeError, FrontmatterError) as exc:
            report("bad-frontmatter", ERROR, str(exc), path)
            continue
        node, problems = _node(kind, data, path)
        for code, problem in problems:
            report(code, ERROR, problem, path)
        if node is None:
            continue
        if node.id in nodes:
            report(
                "duplicate-id",
                ERROR,
                "%s is already declared by %s" % (node.id, nodes[node.id].path),
                path,
            )
            continue
        nodes[node.id] = node
        edges.extend(_edges(node, data))

    # An evidence edge targets a synthesized artifact node. It has to exist before
    # the dangling pass: two decisions pinning one file share the node, and a file
    # that is gone is a drift finding, never a dangling reference.
    for edge in edges:
        if edge.kind != EVIDENCE:
            continue
        repo, path = _artifact_target(edge.dst)
        nodes.setdefault(
            edge.dst,
            Node(edge.dst, ARTIFACT, "%s:%s" % (repo or "registry", path), INVARIANT_STATUS, ""),
        )

    for edge in edges:
        if edge.dst in nodes:
            continue
        owner = nodes.get(edge.src)
        report(
            "dangling-ref",
            ERROR,
            "%s %s %s, which is not in the registry" % (edge.src, edge.kind, edge.dst),
            owner.path if owner else "",
        )

    for edge in edges:
        declared = nodes.get(edge.dst)
        owner = nodes.get(edge.src)
        path = owner.path if owner else ""
        if declared is None:
            continue
        if edge.kind in PARENT_VERB and declared.kind != "feature":
            report(
                "bad-parent",
                ERROR,
                "%s %s %s, which is a %s, not a feature"
                % (edge.src, PARENT_VERB[edge.kind], edge.dst, declared.kind),
                path,
            )
        if edge.kind == SUPERSEDES and declared.kind != DECISION:
            report(
                "bad-supersede",
                ERROR,
                "%s supersedes %s, which is a %s, not a decision"
                % (edge.src, edge.dst, declared.kind),
                path,
            )

    # Supersession has two sides: the old record only reads as retired when its
    # own status says so, and a retired record nobody replaced is a dead end.
    replaced = {edge.dst for edge in edges if edge.kind == SUPERSEDES}
    for edge in edges:
        old = nodes.get(edge.dst)
        owner = nodes.get(edge.src)
        # A target that is not a decision is already reported as bad-supersede.
        if edge.kind != SUPERSEDES or old is None or old.kind != DECISION:
            continue
        if old.status == "superseded":
            continue
        report(
            "supersede-undeclared",
            ERROR,
            "%s supersedes %s, whose status is %s, not superseded"
            % (edge.src, edge.dst, old.status),
            owner.path if owner else "",
        )
    for node in nodes.values():
        if node.kind == DECISION and node.status == "superseded" and node.id not in replaced:
            report(
                "orphan-supersede",
                WARNING,
                "%s is superseded but no decision supersedes it" % node.id,
                node.path,
            )

    parents = {edge.src for edge in edges if edge.kind == BELONGS_TO}
    for node in nodes.values():
        if node.kind == "task" and node.id not in parents:
            report("orphan-task", WARNING, "%s belongs to no feature" % node.id, node.path)

    return Scan(nodes, tuple(edges), tuple(findings))


def load(root, repos_root=None):
    """Parse the registry into a graph. Rejected files are `check`'s findings.

    Each edge carrying an expectation gains the current address of what it pins,
    so a renderer can tell drift from a stale expectation without touching disk.
    """
    parsed = scan(root)
    edges = tuple(_with_actual(edge, parsed.nodes, root, repos_root) for edge in parsed.edges)
    return Graph(root, parsed.nodes, edges)


def _with_actual(edge, nodes, root, repos_root=None):
    """The edge itself, except an expectation, which gains the current address."""
    if not edge.expect:
        return edge
    if edge.kind == PINS:
        pinned = nodes.get(edge.dst)
        if pinned is None or pinned.kind != "invariant":
            return edge
        try:
            return replace(edge, actual=invariant_sha(root, pinned.path))
        except OSError:
            return edge
    if edge.kind == EVIDENCE:
        repo, path = _artifact_target(edge.dst)
        return replace(edge, actual=content_sha(root, repo, path, repos_root))
    return edge


def blob_sha(data):
    """Git's blob address for `data`: the object header plus the bytes."""
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


def invariant_sha(root, path):
    """An invariant's content address: the git blob sha of its bytes."""
    with open(os.path.join(root, path), "rb") as handle:
        return blob_sha(handle.read())


def resolve_repo(repos_root, repo):
    """The one checkout named `repo` under <repos-root>/*/*/, or the reason there is none."""
    matches = []
    for host in _names(repos_root):
        for owner in _names(os.path.join(repos_root, host)):
            candidate = os.path.join(repos_root, host, owner, repo)
            if os.path.isdir(candidate):
                matches.append(candidate)
    if not matches:
        return None, "evidence-unavailable"
    if len(matches) > 1:
        return None, "evidence-ambiguous"
    return matches[0], None


def content_sha(root, repo, path, repos_root=None):
    """An evidence target's content address; None when the repo or file is absent.

    A bare `repo` resolves under <repos-root>/*/*/<repo>. With no root nothing
    outside the registry is read, so the hermetic gate cannot depend on clones.
    """
    if repo is None:
        target = os.path.join(root, path)
    else:
        base, _ = resolve_repo(repos_root, repo) if repos_root else (None, None)
        if base is None:
            return None
        target = os.path.join(base, path)
    try:
        with open(target, "rb") as handle:
            return blob_sha(handle.read())
    except OSError:
        return None


@contextmanager
def derived(graph):
    """A throwaway SQLite mirror of the graph; the file is removed on exit."""
    handle, db = tempfile.mkstemp(prefix="sdlc-graph-", suffix=".db")
    os.close(handle)
    conn = sqlite3.connect(db)
    try:
        conn.executescript(SCHEMA)
        conn.executemany(
            "INSERT OR IGNORE INTO nodes (id, kind, status) VALUES (?, ?, ?)",
            [(node.id, node.kind, node.status) for node in graph.nodes.values()],
        )
        conn.executemany(
            "INSERT INTO edges (src, dst, kind) VALUES (?, ?, ?)",
            [(edge.src, edge.dst, edge.kind) for edge in graph.edges],
        )
        conn.commit()
        yield conn
    finally:
        conn.close()
        if os.path.exists(db):
            os.unlink(db)


def _closure(kind):
    """The reachability query for one edge kind."""
    return CLOSURE % {"kind": kind}


def transitive_blockers(graph, node_id):
    """Every node reachable from `node_id` along blocked-by edges, sorted."""
    with derived(graph) as conn:
        rows = conn.execute(_closure(BLOCKED_BY) + " WHERE start = ?", (node_id,)).fetchall()
    return tuple(sorted({node for _, node in rows}))


def view(graph, what):
    """The subgraph `graph --what` renders: `work` drops decisions, `decisions` drops work.

    An edge survives only with both ends in the view, so a `decided_by` edge
    leaves the decisions view with the feature it names instead of dangling.
    """
    if what == "all":
        return graph
    kinds = (DECISION, ARTIFACT) if what == "decisions" else ("feature", "task", "invariant")
    nodes = {node_id: node for node_id, node in graph.nodes.items() if node.kind in kinds}
    edges = tuple(edge for edge in graph.edges if edge.src in nodes and edge.dst in nodes)
    return Graph(graph.root, nodes, edges)


def evidence_state(node, edges):
    """`current`, `stale`, `unknown`, or `historical` for a decision's evidence edges.

    Derived and never written (§4.3): a retired record is history whatever its
    pins say, and a pin neither side could read is unknown, not current.
    """
    if node.status not in ACTIVE_DECISION_STATUSES:
        return "historical"
    if any(edge.actual is None for edge in edges):
        return "unknown"
    if any(edge.actual != edge.expect for edge in edges):
        return "stale"
    return "current"


def supersession_chain(graph, node_id):
    """Every `supersedes` edge in `node_id`'s lineage, as (newer, older) pairs.

    Both directions are walked: a record that replaced this one is the current
    head of the chain, and a reader who asked about the old record needs it.
    """
    older, newer = {}, {}
    for edge in graph.edges:
        if edge.kind != SUPERSEDES:
            continue
        # A target outside the graph is `check`'s dangling-ref finding; `why`
        # cannot print a status for a record that does not exist.
        if edge.src in graph.nodes and edge.dst in graph.nodes:
            older.setdefault(edge.src, set()).add(edge.dst)
            newer.setdefault(edge.dst, set()).add(edge.src)
    lineage = {node_id}
    frontier = [node_id]
    while frontier:
        current = frontier.pop()
        for neighbour in older.get(current, set()) | newer.get(current, set()):
            if neighbour not in lineage:
                lineage.add(neighbour)
                frontier.append(neighbour)
    return tuple(
        sorted((src, dst) for src in lineage for dst in older.get(src, set()))
    )


def governing_decisions(graph, declared, repo, path):
    """The decisions that name `repo`+`path`, by evidence pin or by scope glob, sorted."""
    artifact = _artifact_id(repo, path)
    pinned = {edge.src for edge in graph.edges if edge.kind == EVIDENCE and edge.dst == artifact}
    globbed = {
        decision
        for decision, globs in declared.items()
        if decision in graph.nodes
        and any(scope_matches(scope, repo, path) for scope in globs)
    }
    return tuple(sorted(pinned | globbed))


def _cycle_findings(conn, graph, kind):
    """One finding per strongly connected set of nodes joined by `kind` edges.

    Mutual reachability is the SCC relation, so the closure rows alone decide
    every cycle and no cycle can hide behind another one's shortest path. A
    node that reaches itself is a component of one, i.e. a self-loop.
    """
    reached = {}
    for start, node in conn.execute(_closure(kind)):
        reached.setdefault(start, set()).add(node)
    components = {
        frozenset(
            node
            for node in reached.get(start, set()) | {start}
            if node == start or start in reached.get(node, set())
        )
        for start in reached
    }
    findings = []
    for members in sorted(components, key=sorted):
        only = next(iter(members)) if len(members) == 1 else None
        if only is not None and only not in reached.get(only, set()):
            continue
        ordered = sorted(members)
        owner = graph.nodes.get(ordered[0])
        findings.append(
            Finding(
                "cycle",
                ERROR,
                "%s cycle: %s" % (kind, ", ".join(ordered)),
                owner.path if owner else "",
            )
        )
    return findings


def _drift_findings(graph, root):
    """Compare each pin against the invariant body it claims to freeze."""
    findings = []
    for edge in graph.edges:
        if edge.kind != PINS:
            continue
        pinned = graph.nodes.get(edge.dst)
        owner = graph.nodes.get(edge.src)
        path = owner.path if owner else ""
        if pinned is None:
            continue
        if pinned.kind != "invariant":
            findings.append(
                Finding(
                    "dangling-ref",
                    ERROR,
                    "%s pins %s, which is a %s, not an invariant"
                    % (edge.src, edge.dst, pinned.kind),
                    path,
                )
            )
            continue
        # Re-read the body: `check` is the gate over what is on disk right now,
        # while a render reports the graph it was handed.
        try:
            actual = invariant_sha(root, pinned.path)
        except OSError:
            continue
        if actual != edge.expect:
            findings.append(
                Finding(
                    "invariant-drift",
                    ERROR,
                    "%s pins %s at %s but the body hashes to %s"
                    % (edge.src, edge.dst, edge.expect or "-", actual),
                    path,
                )
            )
    return findings


def _evidence_findings(graph, root, repos_root=None, strict=False):
    """Resolve each active decision's evidence; a historical record is a snapshot.

    A registry-relative entry is always resolved, so the hermetic gate sees its
    drift. A cross-repo entry is a warning instead of an error unless the caller
    names a repos root: the default verdict must not depend on which clones exist.
    With a root, `strict` (the drift gate) refuses to guess at a repo it cannot
    resolve, because a gate that skipped it would report green over nothing.
    """
    findings = []
    for edge in graph.edges:
        if edge.kind != EVIDENCE:
            continue
        owner = graph.nodes.get(edge.src)
        if owner is None or owner.status not in ACTIVE_DECISION_STATUSES:
            continue
        repo, path = _artifact_target(edge.dst)
        label = "%s:%s" % (repo or "registry", path)
        if repo is not None and repos_root is None:
            findings.append(
                Finding(
                    "evidence-unverified",
                    WARNING,
                    "%s pins %s in another repo, which needs a repos root to verify"
                    % (edge.src, label),
                    owner.path,
                )
            )
            continue
        if repo is not None:
            _, problem = resolve_repo(repos_root, repo)
            if problem is not None:
                findings.append(
                    Finding(
                        problem,
                        ERROR if strict else WARNING,
                        "%s pins %s, whose repo %s matches %s under %s"
                        % (edge.src, label, repo, REPO_PROBLEM[problem], repos_root),
                        owner.path,
                    )
                )
                continue
        actual = content_sha(root, repo, path, repos_root)
        if actual is None:
            findings.append(
                Finding(
                    "evidence-missing",
                    ERROR,
                    "%s pins %s, which is not a file" % (edge.src, label),
                    owner.path,
                )
            )
        elif actual != edge.expect:
            findings.append(
                Finding(
                    "evidence-drift",
                    ERROR,
                    "%s pins %s at %s but the file hashes to %s"
                    % (edge.src, label, edge.expect, actual),
                    owner.path,
                )
            )
    return findings


def _unevidenced_findings(graph, rejected):
    """An accepted decision must point at something; `rejected` paths already failed to."""
    evidenced = {edge.src for edge in graph.edges if edge.kind in (EVIDENCE, PINS)}
    return [
        Finding(
            "unevidenced-decision",
            WARNING,
            "%s is accepted but pins no evidence and no invariant" % node.id,
            node.path,
        )
        for node in graph.nodes.values()
        if node.kind == DECISION
        and node.status == "accepted"
        and node.id not in evidenced
        and node.path not in rejected
    ]


def _empty_finding(root):
    """A gate over nothing proves nothing, so an empty registry is an error."""
    if not os.path.isdir(root):
        return Finding("empty-registry", ERROR, "%s is not a directory" % root, root)
    return Finding("empty-registry", ERROR, "no nodes found under %s" % root, root)


def check(graph, root, repos_root=None):
    """The registry gate, hermetic unless a repos root resolves cross-repo evidence."""
    return _findings(graph, root, repos_root, strict=False)


def drift(graph, root, repos_root):
    """The evidence gate: every pin must resolve, so a repo it cannot find is an error.

    Same findings as `check`; only an uncloned or ambiguous repo changes level.
    """
    if not repos_root:
        raise ValueError("drift needs a repos root; sdlc_graph.check is the hermetic gate")
    return _findings(graph, root, repos_root, strict=True)


def _findings(graph, root, repos_root=None, strict=False):
    """All findings for a graph. Parsing findings ride along because the Graph is pure data."""
    findings = list(scan(root).findings)
    if not graph.nodes:
        findings.append(_empty_finding(root))
    findings.extend(_drift_findings(graph, root))
    findings.extend(_evidence_findings(graph, root, repos_root, strict))
    findings.extend(
        _unevidenced_findings(
            graph, {finding.path for finding in findings if finding.code == "bad-evidence"}
        )
    )
    with derived(graph) as conn:
        findings.extend(_cycle_findings(conn, graph, BLOCKED_BY))
        findings.extend(_cycle_findings(conn, graph, SUPERSEDES))
    return sorted(findings, key=lambda finding: (finding.path, finding.code, finding.message))
