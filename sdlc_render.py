"""Render an sdlc graph as Mermaid source or plain-text ASCII.

The renderer duck-types its input so it never imports the graph module: a node
has .id/.kind/.title/.status/.path, an edge .src/.dst/.kind/.expect/.actual,
and a graph .root/.nodes/.edges. Keeping the dependency one-way lets either module
import first. Output is deterministic (everything sorted), stdlib only, and
free of ANSI escapes so it can be diffed and golden-tested.
"""

from __future__ import annotations

import heapq
import re
import textwrap
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from sdlc_graph import Edge, Graph, Node

# Mermaid node ids reject colons, quotes, and dashes, so the kind becomes a
# one-letter prefix and everything else collapses to underscores.
KIND_PREFIX = {"feature": "f", "task": "t", "invariant": "i", "inv": "i", "decision": "d"}

STATUS_MARK = {
    "done": "✓",
    "approved": "✓",
    "in-progress": "▸",
    "stale": "▸",
    "todo": "▢",
    "canceled": "✗",
    "accepted": "✓",
    "proposed": "▢",
    "superseded": "↩",
    "deprecated": "✗",
}

STATUS_BOX = {"done": "[x]", "in-progress": "[~]", "todo": "[ ]", "canceled": "[-]"}

_INDENT_RE = re.compile(r"^(\s*)")

# Dash-terminated CSS class names are unreliable in mermaid selectors.
CLASS_STYLE = {
    "done": "fill:#d7f5d3,stroke:#2f7d32,color:#12250f",
    "inProgress": "fill:#d6e6ff,stroke:#2f5d9e,color:#0f1c2e",
    "todo": "fill:#f2f2f2,stroke:#8a8a8a,color:#1b1b1b",
    "blocked": "fill:#ffd9d9,stroke:#b23c3c,color:#2b0f0f",
    "invariant": "fill:#efe4ff,stroke:#6b46a8,color:#1d1030",
    "drift": "fill:#ffd9d9,stroke:#b23c3c,color:#2b0f0f",
}


def _status(node) -> str:
    return str(getattr(node, "status", "") or "").strip().lower().replace(" ", "-")


def _title(node) -> str:
    return " ".join(str(getattr(node, "title", "") or "").split())


def _nodes(graph) -> dict:
    return dict(getattr(graph, "nodes", {}) or {})


def _edges(graph) -> tuple:
    return tuple(getattr(graph, "edges", ()) or ())


def _sanitize(node) -> str:
    key, _, rest = str(getattr(node, "id", "") or "").partition(":")
    slug = re.sub(r"[^0-9A-Za-z_]", "_", rest or "unnamed")
    prefix = KIND_PREFIX.get(key) or KIND_PREFIX.get(getattr(node, "kind", "")) or "n"
    return "%s_%s" % (prefix, slug)


def _identifiers(graph) -> dict:
    """Map node id -> mermaid id, disambiguating collisions in id order."""
    used: set = set()
    alias: dict = {}
    for node_id in sorted(_nodes(graph)):
        base = _sanitize(_nodes(graph)[node_id])
        candidate, suffix = base, 2
        while candidate in used:
            candidate = "%s_%d" % (base, suffix)
            suffix += 1
        used.add(candidate)
        alias[node_id] = candidate
    return alias


def _quoted(text: str) -> str:
    # mermaid has no escaping inside a quoted label; an entity is the only safe
    # way to keep a double quote in a title.
    return text.replace('"', "#quot;")


def _feature_of(graph) -> dict:
    """Map child id -> feature id from belongs_to edges, tolerant of direction."""
    nodes = _nodes(graph)
    parent: dict = {}
    for edge in _edges(graph):
        if getattr(edge, "kind", "") != "belongs_to":
            continue
        src, dst = nodes.get(getattr(edge, "src", "")), nodes.get(getattr(edge, "dst", ""))
        if src is None or dst is None:
            continue
        if getattr(src, "kind", "") == "task" and getattr(dst, "kind", "") == "feature":
            child, feature = src.id, dst.id
        elif getattr(dst, "kind", "") == "task" and getattr(src, "kind", "") == "feature":
            child, feature = dst.id, src.id
        else:
            child, feature = edge.src, edge.dst
        parent.setdefault(child, feature)
    return parent


def _unmet_blockers(graph) -> dict:
    """Map dependent id -> blocker ids whose status is not done."""
    nodes = _nodes(graph)
    unmet: dict = {}
    for edge in _edges(graph):
        if getattr(edge, "kind", "") != "blocked_by":
            continue
        blocker = nodes.get(getattr(edge, "dst", ""))
        if blocker is None or nodes.get(getattr(edge, "src", "")) is None:
            continue
        if _status(blocker) != "done":
            unmet.setdefault(edge.src, []).append(edge.dst)
    return unmet


def _node_class(node_id: str, node, unmet: dict, drift: frozenset = frozenset()) -> str:
    # An invariant is a pinned claim, not work with a lifecycle of its own; one
    # whose pin no longer matches its body is the thing this graph exists to show.
    if getattr(node, "kind", "").startswith("inv"):
        return "drift" if node_id in drift else "invariant"
    if getattr(node, "kind", "") == "decision":
        # A decision has no blockers: it is current, awaiting approval, or history.
        status = _status(node)
        if status == "accepted":
            return "done"
        if status in ("superseded", "deprecated"):
            return "invariant"
        return "todo"
    if node_id in unmet:
        return "blocked"
    status = _status(node)
    if status in ("done", "approved"):
        return "done"
    if status in ("in-progress", "stale"):
        return "inProgress"
    return "todo"


def _declaration(alias: str, node, marker: bool = True) -> str:
    label = _quoted(_title(node))
    if marker:
        mark = STATUS_MARK.get(_status(node), "")
        label = "%s %s" % (label, mark) if mark else label
    return '%s["%s"]' % (alias, label)


def _is_artifact(node) -> bool:
    return getattr(node, "kind", "") == "artifact"


def _edge_key(edge) -> tuple:
    return (str(getattr(edge, "kind", "")), str(getattr(edge, "src", "")), str(getattr(edge, "dst", "")))


def _edge_lines(graph, alias: dict) -> list:
    nodes = _nodes(graph)
    lines: list = []
    for edge in sorted(_edges(graph), key=_edge_key):
        src, dst = getattr(edge, "src", ""), getattr(edge, "dst", "")
        if src not in nodes or dst not in nodes or src not in alias or dst not in alias:
            continue
        # Artifacts are synthesized for the gate, not drawn: the decision line
        # reports how much evidence a decision stands on instead.
        if _is_artifact(nodes[src]) or _is_artifact(nodes[dst]):
            continue
        a, b = alias[src], alias[dst]
        kind = getattr(edge, "kind", "")
        if kind == "belongs_to":
            continue  # membership is already expressed by the subgraph
        if kind == "blocked_by":
            # Edges store src=dependent, dst=blocker; the arrow reads "dependent blocked by blocker".
            lines.append("    %s -->|blocked by| %s" % (a, b))
        elif kind == "pins":
            # The pinning feature points at the invariant it pins, whichever way it was stored.
            left, right = (b, a) if getattr(nodes[src], "kind", "").startswith("inv") else (a, b)
            lines.append("    %s -->|pins| %s" % (left, right))
        elif kind == "supersedes":
            lines.append("    %s -.->|supersedes| %s" % (a, b))
        elif kind == "decided_by":
            # No subgraph carries this membership, so the edge has to say it.
            lines.append("    %s -.-> %s" % (a, b))
        else:
            lines.append("    %s --> %s" % (a, b))
    return lines


def to_mermaid(graph, style: bool = True) -> str:
    """Render the graph as mermaid flowchart source (no fences, no trailing whitespace).

    style=False omits classDef/class lines, which ascii renderers mistake for nodes.
    """
    nodes = _nodes(graph)
    alias = _identifiers(graph)
    unmet = _unmet_blockers(graph)
    parent = _feature_of(graph)

    features = sorted(node_id for node_id, node in nodes.items() if getattr(node, "kind", "") == "feature")
    tasks = sorted(node_id for node_id, node in nodes.items() if getattr(node, "kind", "") == "task")
    invariants = sorted(node_id for node_id, node in nodes.items() if getattr(node, "kind", "").startswith("inv"))
    decisions = sorted(node_id for node_id, node in nodes.items() if getattr(node, "kind", "") == "decision")

    lines = ["flowchart BT", ""]
    for feature in features:
        lines.append('    subgraph sg_%s["%s"]' % (alias[feature], _quoted(_title(nodes[feature]))))
        lines.append("        " + _declaration(alias[feature], nodes[feature]))
        for task in tasks:
            if parent.get(task) == feature:
                lines.append("        " + _declaration(alias[task], nodes[task]))
        lines.append("    end")
        lines.append("")

    orphans = sorted(task for task in tasks if parent.get(task) not in features)
    if orphans:
        lines.append('    subgraph sg_unassigned["unassigned"]')
        for task in orphans:
            lines.append("        " + _declaration(alias[task], nodes[task]))
        lines.append("    end")
        lines.append("")

    lines.append('    subgraph sg_invariants["invariants"]')
    for invariant in invariants:
        lines.append("        " + _declaration(alias[invariant], nodes[invariant]))
    lines.append("    end")
    lines.append("")

    if decisions:
        lines.append('    subgraph sg_decisions["decisions"]')
        for decision in decisions:
            lines.append("        " + _declaration(alias[decision], nodes[decision]))
        lines.append("    end")
        lines.append("")

    lines.extend(_edge_lines(graph, alias))
    lines.append("")

    if style:
        for name in ("done", "inProgress", "todo", "blocked", "invariant", "drift"):
            lines.append("    classDef %s %s" % (name, CLASS_STYLE[name]))
        lines.append("")

        drift = _drifting(graph)
        for node_id in sorted(nodes):
            if _is_artifact(nodes[node_id]):
                continue
            lines.append(
                "    class %s %s" % (alias[node_id], _node_class(node_id, nodes[node_id], unmet, drift))
            )

    return "\n".join(lines).strip("\n")


def _dependency_order(graph, task_ids: list) -> tuple:
    """Blocker-first order for one feature; leftover cycle members come last, id-sorted."""
    members = set(task_ids)
    blockers: dict = {task: set() for task in task_ids}
    for edge in _edges(graph):
        src, dst = getattr(edge, "src", ""), getattr(edge, "dst", "")
        if getattr(edge, "kind", "") == "blocked_by" and src in members and dst in members:
            blockers[src].add(dst)

    waiting = {task: set(deps) for task, deps in blockers.items()}
    dependents: dict = {task: set() for task in task_ids}
    for task, deps in waiting.items():
        for dep in deps:
            dependents[dep].add(task)

    ready = [task for task in task_ids if not waiting[task]]
    heapq.heapify(ready)
    order: list = []
    while ready:
        task = heapq.heappop(ready)
        order.append(task)
        for dependent in sorted(dependents.get(task, ())):
            waiting[dependent].discard(task)
            if not waiting[dependent]:
                heapq.heappush(ready, dependent)

    cycle = sorted(members - set(order))
    return order + cycle, set(cycle)


def _plural(count: int, noun: str) -> str:
    return "%d %s%s" % (count, noun, "" if count == 1 else "s")


def _pins(graph, inv_id: str) -> list:
    return [
        edge
        for edge in _edges(graph)
        if getattr(edge, "kind", "") == "pins"
        and inv_id in (getattr(edge, "src", ""), getattr(edge, "dst", ""))
    ]


def _drifted(edge) -> bool:
    """A pin drifted when it records an address the body no longer hashes to."""
    expect = getattr(edge, "expect", None)
    return bool(expect) and expect != getattr(edge, "actual", None)


def _drifting(graph) -> frozenset:
    """Every invariant whose pin disagrees with the address load() computed."""
    nodes = _nodes(graph)
    drifted = set()
    for edge in _edges(graph):
        if getattr(edge, "kind", "") != "pins" or not _drifted(edge):
            continue
        for node in (nodes.get(edge.src), nodes.get(edge.dst)):
            if node is not None and getattr(node, "kind", "").startswith("inv"):
                drifted.add(node.id)
    return frozenset(drifted)


def _pin_verdict(graph, inv_id: str) -> str:
    """DRIFT, pinned ok, or unpinned -- never a verdict the data cannot support."""
    pins = _pins(graph, inv_id)
    if not pins:
        return "unpinned"
    if any(_drifted(edge) for edge in pins):
        return "DRIFT"
    return "pinned ok" if any(getattr(edge, "expect", None) for edge in pins) else "unpinned"


def _task_lines(graph, nodes, task_ids: list, sentences: dict) -> list:
    """One line per task, blocker-first, cycle members last and marked."""
    order, cycle = _dependency_order(graph, task_ids)
    lines: list = []
    for task in order:
        box = STATUS_BOX.get(_status(nodes[task]), "[ ]")
        line = "  %s %s" % (box, _title(nodes[task]))
        if task in cycle:
            line += "  (cycle)"
        blockers = sorted(sentences.get(task, ()))
        if blockers:
            names = ", ".join(_title(nodes[blocker]) or blocker for blocker in blockers)
            line += "  <- blocked by: %s" % names
        lines.append(line)
    return lines


def _wrap(line: str, width: int) -> list:
    """Wrap to width, hanging continuations so a sentence stays one item."""
    if width <= 0 or len(line) <= width:
        return [line]
    indent = _INDENT_RE.match(line).group(1)
    body = line[len(indent):]
    return textwrap.wrap(
        body,
        width=width,
        initial_indent=indent,
        subsequent_indent=indent + "    ",
        break_long_words=False,
        break_on_hyphens=False,
    ) or [line]


def _superseded(graph) -> dict:
    """Map decision id -> the ids it replaces, from the edges it declares."""
    replaced: dict = {}
    for edge in _edges(graph):
        if getattr(edge, "kind", "") == "supersedes":
            replaced.setdefault(getattr(edge, "src", ""), set()).add(getattr(edge, "dst", ""))
    return replaced


def _evidence_edges(graph, decision_id: str) -> list:
    return [
        edge
        for edge in _edges(graph)
        if getattr(edge, "kind", "") == "evidence" and getattr(edge, "src", "") == decision_id
    ]


def _evidence_state(node, edges: list) -> str:
    """current, stale, unknown, or historical -- derived from the graph, never stored."""
    if _status(node) in ("superseded", "deprecated"):
        return "historical"
    # A None address is a repo or file the load could not see; drift needs both.
    if any(getattr(edge, "actual", None) is None for edge in edges):
        return "unknown"
    if any(_drifted(edge) for edge in edges):
        return "stale"
    return "current"


def _decision_lines(graph, nodes, decision_ids: list) -> list:
    """One line per decision: id, title, status, evidence count, and what it supersedes."""
    replaced = _superseded(graph)
    id_width = max(len(decision) for decision in decision_ids)
    title_width = max(len(_title(nodes[decision])) for decision in decision_ids)
    lines: list = []
    for decision in decision_ids:
        line = "  %s  %s  %s" % (
            decision.ljust(id_width),
            _title(nodes[decision]).ljust(title_width),
            _status(nodes[decision]),
        )
        # A decision that pins nothing reads as before: the column exists to show
        # how much evidence a rule stands on, not to say "none" on every line.
        evidence = _evidence_edges(graph, decision)
        if evidence:
            line += "  %d evidence, %s" % (
                len(evidence),
                _evidence_state(nodes[decision], evidence),
            )
        older = sorted(replaced.get(decision, ()))
        if older:
            line += "  supersedes %s" % ", ".join(older)
        lines.append(line)
    return lines


def to_ascii(graph, width: int = 0) -> str:
    """Render the graph as text grouped by feature; ASCII/Unicode only, no ANSI."""
    nodes = _nodes(graph)
    parent = _feature_of(graph)

    features = sorted(node_id for node_id, node in nodes.items() if getattr(node, "kind", "") == "feature")
    tasks = sorted(node_id for node_id, node in nodes.items() if getattr(node, "kind", "") == "task")
    invariants = sorted(node_id for node_id, node in nodes.items() if getattr(node, "kind", "").startswith("inv"))
    decisions = sorted(node_id for node_id, node in nodes.items() if getattr(node, "kind", "") == "decision")

    sentences: dict = {}
    for edge in _edges(graph):
        if getattr(edge, "kind", "") == "blocked_by" and edge.src in nodes and edge.dst in nodes:
            sentences.setdefault(edge.src, set()).add(edge.dst)

    lines: list = []
    for feature in features:
        owned = [task for task in tasks if parent.get(task) == feature]
        done = sum(1 for task in owned if _status(nodes[task]) == "done")
        if lines:
            lines.append("")
        lines.append(
            "%s (%s, %d done)" % (_title(nodes[feature]), _plural(len(owned), "task"), done)
        )
        lines.extend(_task_lines(graph, nodes, owned, sentences))

    # Same rule as mermaid's sg_unassigned: a task whose parent is not a
    # feature node is still in the graph, so the text has to show it.
    unassigned = [task for task in tasks if parent.get(task) not in features]
    if unassigned:
        if lines:
            lines.append("")
        lines.append("unassigned (%s)" % _plural(len(unassigned), "task"))
        lines.extend(_task_lines(graph, nodes, unassigned, sentences))

    if lines:
        lines.append("")
    lines.append("invariants (%d)" % len(invariants))
    if invariants:
        id_width = max(len(inv_id) for inv_id in invariants)
        title_width = max(len(_title(nodes[inv_id])) for inv_id in invariants)
        for inv_id in invariants:
            lines.append(
                "  %s  %s  %s"
                % (inv_id.ljust(id_width), _title(nodes[inv_id]).ljust(title_width), _pin_verdict(graph, inv_id))
            )

    # Only when one exists: a registry of features alone keeps the terse one-line output.
    if decisions:
        lines.append("")
        lines.append("decisions (%d)" % len(decisions))
        lines.extend(_decision_lines(graph, nodes, decisions))

    if width > 0:
        lines = [wrapped for line in lines for wrapped in _wrap(line, width)]

    return "\n".join(lines)
