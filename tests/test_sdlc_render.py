"""Renderer tests over hand-built SimpleNamespace graphs, plus one loaded from disk."""

import os
import re
import tempfile
import unittest
from types import SimpleNamespace

import support  # noqa: F401  -- inserts sdlc/ onto sys.path

import sdlc_graph
import sdlc_render


def node(node_id, kind, title, status="todo"):
    return SimpleNamespace(id=node_id, kind=kind, title=title, status=status, path="")


def edge(src, dst, kind, expect=None, actual=None):
    return SimpleNamespace(src=src, dst=dst, kind=kind, expect=expect, actual=actual)


def graph(*nodes, edges=(), root="feature:alpha"):
    return SimpleNamespace(
        root=root,
        nodes={node.id: node for node in nodes},
        edges=tuple(edges),
    )


def sample(reverse=False):
    nodes = [
        node("feature:alpha", "feature", "Alpha", "in-progress"),
        node("task:design", "task", "Design", "done"),
        node("task:build", "task", "Build", "in-progress"),
        node("task:ship", "task", "Ship", "todo"),
        node("inv:count", "inv", "Count", "done"),
        node("inv:hash", "inv", "Hash", "done"),
    ]
    edges = [
        edge("task:build", "feature:alpha", "belongs_to"),
        edge("task:design", "feature:alpha", "belongs_to"),
        edge("task:ship", "feature:alpha", "belongs_to"),
        edge("task:build", "task:design", "blocked_by"),
        edge("task:ship", "task:build", "blocked_by"),
        edge("inv:count", "task:ship", "pins", "abc123", "abc123"),
        edge("inv:hash", "task:build", "pins", "abc123", "abc123"),
    ]
    if reverse:
        nodes.reverse()
        edges.reverse()
    return graph(*nodes, edges=edges)


MARKERS = set("✓▸▢✗")
VERDICTS = ("DRIFT", "pinned ok", "unpinned")


def orphaned():
    """A feature with one task, plus a task no feature owns."""
    return graph(
        node("feature:alpha", "feature", "Alpha"),
        node("task:build", "task", "Build", "done"),
        node("task:orphan", "task", "Orphan", "todo"),
        node("inv:count", "inv", "Count"),
        edges=[
            edge("task:build", "feature:alpha", "belongs_to"),
            edge("task:orphan", "feature:ghost", "belongs_to"),
            edge("inv:count", "task:build", "pins", "abc", "abc"),
        ],
    )


def declared_titles(out):
    """Titles of the nodes a mermaid render declares, status marks stripped."""
    titles = set()
    for match in re.finditer(r'^\s+\w+\["(.*)"\]$', out, re.MULTILINE):
        label = match.group(1)
        if label and label[-1] in MARKERS:
            label = label[:-1].rstrip()
        titles.add(label)
    return titles


def shown_titles(out):
    """Titles of the nodes an ascii render shows, whatever section they land in."""
    titles = set()
    for line in out.splitlines():
        header = re.match(r"^(.*) \(\d+ tasks?, \d+ done\)$", line)
        task = re.match(r"^ {2}\[[ x~-]\] (.*)$", line)
        if header:
            titles.add(header.group(1))
        elif task:
            titles.add(re.split(r"  \(cycle\)|  <- blocked by: ", task.group(1))[0])
        elif line.startswith("  ") and line.strip().endswith(VERDICTS):
            body = line.strip()
            for verdict in VERDICTS:
                if body.endswith("  " + verdict):
                    titles.add(re.split(r" {2,}", body[: -len(verdict)].strip())[-1])
                    break
    return titles


class MermaidTests(unittest.TestCase):
    def test_header_and_subgraphs(self):
        out = sdlc_render.to_mermaid(sample())
        self.assertTrue(out.startswith("flowchart BT"))
        self.assertIn('subgraph sg_f_alpha["Alpha"]', out)
        self.assertIn('subgraph sg_invariants["invariants"]', out)
        self.assertNotIn("```", out)

    def test_ids_are_sanitized(self):
        out = sdlc_render.to_mermaid(sample())
        self.assertIn('f_alpha["Alpha ▸"]', out)
        self.assertIn('t_design["Design ✓"]', out)
        self.assertIn('t_build["Build ▸"]', out)
        self.assertIn('i_count["Count ✓"]', out)
        for illegal in (":", "-"):
            self.assertNotIn("%s[" % illegal, out)
        self.assertNotIn("feature:", out)
        self.assertNotIn("task:", out)

    def test_blocked_by_edge_reads_dependent_to_blocker(self):
        out = sdlc_render.to_mermaid(sample())
        self.assertIn("t_build -->|blocked by| t_design", out)
        self.assertIn("t_ship -->|blocked by| t_build", out)
        self.assertNotIn("t_design -->|blocked by| t_build", out)

    def test_pins_and_membership_edges(self):
        out = sdlc_render.to_mermaid(sample())
        self.assertIn("t_ship -->|pins| i_count", out)
        self.assertNotIn("belongs_to", out)

    def test_styles_and_blocked_class(self):
        out = sdlc_render.to_mermaid(sample())
        for name in ("done", "inProgress", "todo", "blocked", "invariant"):
            self.assertIn("classDef %s " % name, out)
        self.assertIn("class t_ship blocked", out)
        self.assertIn("class t_design done", out)

    def test_no_style_omits_classes(self):
        out = sdlc_render.to_mermaid(sample(), style=False)
        self.assertNotIn("classDef", out)
        self.assertNotIn("    class ", out)
        self.assertIn("-->|blocked by|", out)

    def test_deterministic_across_insertion_order(self):
        self.assertEqual(sdlc_render.to_mermaid(sample()), sdlc_render.to_mermaid(sample(reverse=True)))

    def test_no_trailing_whitespace(self):
        out = sdlc_render.to_mermaid(sample())
        for line in out.splitlines():
            self.assertEqual(line, line.rstrip())
        self.assertNotIn(";", out)

    def test_empty_graph(self):
        out = sdlc_render.to_mermaid(graph())
        self.assertTrue(out.startswith("flowchart BT"))
        self.assertIn("sg_invariants", out)


class AsciiTests(unittest.TestCase):
    def test_status_boxes_and_counts(self):
        out = sdlc_render.to_ascii(sample())
        self.assertIn("Alpha (3 tasks, 1 done)", out)
        self.assertIn("  [x] Design", out)
        self.assertIn("  [~] Build", out)
        self.assertIn("  [ ] Ship", out)

    def test_dependency_order_and_blocked_by(self):
        lines = sdlc_render.to_ascii(sample()).splitlines()
        design = next(i for i, line in enumerate(lines) if "Design" in line)
        build = next(i for i, line in enumerate(lines) if "[~] Build" in line)
        ship = next(i for i, line in enumerate(lines) if "Ship" in line)
        self.assertLess(design, build)
        self.assertLess(build, ship)
        self.assertIn("  <- blocked by: Design", lines[build])
        self.assertIn("  <- blocked by: Build", lines[ship])

    def test_invariants_section(self):
        out = sdlc_render.to_ascii(sample())
        self.assertIn("invariants (2)", out)
        self.assertIn("pinned ok", out)
        self.assertNotIn("DRIFT", out)

    def test_unpinned_invariant_says_unpinned(self):
        loose = graph(
            node("feature:alpha", "feature", "Alpha"),
            node("inv:hash", "inv", "Hash", "done"),
        )
        out = sdlc_render.to_ascii(loose)
        self.assertIn("unpinned", out)
        self.assertNotIn("DRIFT", out)

    def test_cycle_falls_back_to_id_order_and_is_marked(self):
        looped = graph(
            node("feature:alpha", "feature", "Alpha"),
            node("task:b", "task", "Bravo"),
            node("task:a", "task", "Alpha task"),
            edges=[
                edge("task:a", "feature:alpha", "belongs_to"),
                edge("task:b", "feature:alpha", "belongs_to"),
                edge("task:a", "task:b", "blocked_by"),
                edge("task:b", "task:a", "blocked_by"),
            ],
        )
        out = sdlc_render.to_ascii(looped)
        self.assertIn("(cycle)", out)
        lines = out.splitlines()
        a = next(i for i, line in enumerate(lines) if line.startswith("  [ ] Alpha task"))
        b = next(i for i, line in enumerate(lines) if line.startswith("  [ ] Bravo"))
        self.assertLess(a, b)  # task:a sorts before task:b

    def test_unassigned_tasks_get_their_own_section(self):
        lines = sdlc_render.to_ascii(orphaned()).splitlines()
        header = lines.index("unassigned (1 task)")
        self.assertTrue(lines[header + 1].startswith("  [ ] Orphan"))

    def test_text_shows_every_node_the_diagram_declares(self):
        rendered = orphaned()
        self.assertEqual(
            shown_titles(sdlc_render.to_ascii(rendered)),
            declared_titles(sdlc_render.to_mermaid(rendered)),
        )

    def test_no_ansi_or_trailing_whitespace(self):
        out = sdlc_render.to_ascii(sample())
        self.assertNotIn("\x1b", out)
        for line in out.splitlines():
            self.assertEqual(line, line.rstrip())

    def test_empty_graph(self):
        out = sdlc_render.to_ascii(graph())
        self.assertEqual(out, "invariants (0)")


class DecisionRenderTests(unittest.TestCase):
    """The kinds step one added: a decision and the supersedes edge it declares."""

    def setUp(self):
        self.decided = graph(
            node("decision:now", "decision", "Now", "accepted"),
            node("decision:old", "decision", "Old", "superseded"),
            edges=[edge("decision:now", "decision:old", "supersedes")],
        )

    def test_mermaid_decision_subgraph_and_dashed_supersedes(self):
        out = sdlc_render.to_mermaid(self.decided)
        self.assertIn('subgraph sg_decisions["decisions"]', out)
        self.assertIn('d_now["Now ✓"]', out)
        self.assertIn("d_now -.->|supersedes| d_old", out)
        self.assertIn("class d_old invariant", out)

    def test_ascii_decisions_come_after_invariants(self):
        lines = sdlc_render.to_ascii(self.decided).splitlines()
        self.assertLess(lines.index("invariants (0)"), lines.index("decisions (2)"))
        self.assertIn("  decision:old  Old  superseded", lines)
        self.assertIn("  decision:now  Now  accepted  supersedes decision:old", lines)

    def test_ascii_omits_the_section_without_decisions(self):
        self.assertNotIn("decisions", sdlc_render.to_ascii(sample()))

    def test_ascii_counts_and_judges_evidence(self):
        pinned = graph(
            node("decision:now", "decision", "Now", "accepted"),
            node("decision:gone", "decision", "Gone", "superseded"),
            edges=[
                edge("decision:now", "artifact:registry:a.py", "evidence", "aaa", "aaa"),
                edge("decision:now", "artifact:registry:b.py", "evidence", "bbb", "ccc"),
                edge("decision:gone", "artifact:registry:a.py", "evidence", "aaa", "aaa"),
            ],
        )
        lines = sdlc_render.to_ascii(pinned).splitlines()
        self.assertIn("  decision:now   Now   accepted  2 evidence, stale", lines)
        self.assertIn("  decision:gone  Gone  superseded  1 evidence, historical", lines)

    def test_mermaid_leaves_the_synthesized_artifacts_out(self):
        pinned = graph(
            node("decision:now", "decision", "Now", "accepted"),
            node("artifact:registry:a.py", "artifact", "registry:a.py", "n/a"),
            edges=[edge("decision:now", "artifact:registry:a.py", "evidence", "aaa", "aaa")],
        )
        out = sdlc_render.to_mermaid(pinned)
        self.assertNotIn("a_registry", out)
        self.assertIn('subgraph sg_decisions["decisions"]', out)


INVARIANT = '+++\nid = "inv:claims"\ntitle = "Claim"\n+++\n%s'
FEATURE = (
    '+++\nid = "feature:owned"\ntitle = "Owned"\nstatus = "todo"\n'
    'invariants = { "inv:claims" = "%s" }\n+++\nprose\n'
)


def write(root, relative, text):
    path = os.path.join(root, relative)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as handle:
        handle.write(text)
    return path


class LoadedDriftTests(unittest.TestCase):
    """The render case that needs load(): a pin the body no longer matches."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = tmp.name
        write(self.root, "invariants/claims.md", INVARIANT % "Claim body.\n")
        sha = sdlc_graph.invariant_sha(self.root, "invariants/claims.md")
        write(self.root, "features/owned/feature.md", FEATURE % sha)

    def test_a_matching_pin_reads_pinned_ok(self):
        pinned = sdlc_graph.load(self.root)
        out = sdlc_render.to_ascii(pinned)
        self.assertIn("pinned ok", out)
        self.assertNotIn("DRIFT", out)
        self.assertNotIn("class i_claims drift", sdlc_render.to_mermaid(pinned))

    def test_a_rewritten_claim_reads_drift(self):
        write(self.root, "invariants/claims.md", INVARIANT % "Claim body, edited.\n")
        drifted = sdlc_graph.load(self.root)

        out = sdlc_render.to_ascii(drifted)
        self.assertIn("DRIFT", out)
        self.assertNotIn("pinned ok", out)

        mermaid = sdlc_render.to_mermaid(drifted)
        self.assertIn("classDef drift ", mermaid)
        self.assertIn("class i_claims drift", mermaid)
        self.assertNotIn("class i_claims invariant", mermaid)


if __name__ == "__main__":
    unittest.main()


class WidthTests(unittest.TestCase):
    def test_no_line_exceeds_the_width(self):
        out = sdlc_render.to_ascii(sample(), width=50)
        for line in out.splitlines():
            self.assertLessEqual(len(line), 50)

    def test_continuations_hang_under_the_item(self):
        out = sdlc_render.to_ascii(sample(), width=30)
        self.assertTrue(any(line.startswith("      ") for line in out.splitlines()))

    def test_zero_width_matches_unbounded_output(self):
        self.assertEqual(sdlc_render.to_ascii(sample(), width=0), sdlc_render.to_ascii(sample()))
