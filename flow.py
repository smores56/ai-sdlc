#!/usr/bin/env python3
"""flow - a file-based SDLC.

Principles are throughlines. Designs are projections of desired state, made of
checkable claims over a declared scope. Decisions are append-only history.
Features are deltas that must land as claims. `dream` reconciles the projection
with the world and emits findings plus proposal skeletons; it never edits a
design, and it runs inside the state checkout, never the tool checkout.
"""
from __future__ import annotations

import argparse
import datetime
import glob as globmod
import hashlib
import os
import re
import shlex
import subprocess
import sys
import tomllib
from dataclasses import dataclass

FENCE = "+++"
CHECK_KINDS = ("grep", "file", "cmd", "judgement")
DECISION_STATUSES = ("proposed", "accepted")
FEATURE_STATUSES = ("proposed", "active", "review", "done", "abandoned")


class FrontmatterError(Exception):
    pass


@dataclass
class Node:
    id: str
    kind: str
    path: str
    data: dict
    body: str


@dataclass
class Finding:
    code: str
    level: str
    message: str
    path: str = ""
    node: str = ""


def rel(root, path):
    return os.path.relpath(path, root)


def parse(path):
    with open(path, encoding="utf-8") as handle:
        text = handle.read()
    lines = text.splitlines()
    if not lines or lines[0].strip() != FENCE:
        raise FrontmatterError("missing %s fence on line 1" % FENCE)
    end = next((i for i in range(1, len(lines)) if lines[i].strip() == FENCE), None)
    if end is None:
        raise FrontmatterError("unterminated %s fence" % FENCE)
    try:
        data = tomllib.loads("\n".join(lines[1:end]))
    except tomllib.TOMLDecodeError as exc:
        raise FrontmatterError(str(exc))
    return data, "\n".join(lines[end + 1:]).strip("\n")


def read(path):
    with open(path, encoding="utf-8", errors="ignore") as handle:
        return handle.read()


def blob(path):
    """Git's content address: the identity a pin freezes."""
    with open(path, "rb") as handle:
        data = handle.read()
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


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


def sources(root):
    found = [("principle", p) for p in _md(os.path.join(root, "principles"))]
    designs = os.path.join(root, "designs")
    found += [("design", p) for p in _md(designs)]
    for group in _dirs(designs):
        found += [("design", p) for p in _md(group)]
    found += [("decision", p) for p in _md(os.path.join(root, "decisions"))]
    for feature in _dirs(os.path.join(root, "features")):
        found.append(("feature", os.path.join(feature, "feature.md")))
        found += [("task", p) for p in _md(os.path.join(feature, "tasks"))]
    return [(kind, path) for kind, path in found if os.path.isfile(path)]


def load(root):
    nodes, findings = {}, []
    for kind, path in sources(root):
        try:
            data, body = parse(path)
        except (FrontmatterError, OSError, UnicodeDecodeError) as exc:
            findings.append(Finding("bad-frontmatter", "error", str(exc), rel(root, path)))
            continue
        nid = data.get("id")
        if not isinstance(nid, str) or not nid.startswith(kind + ":"):
            findings.append(Finding("bad-frontmatter", "error",
                                    'id must be "%s:<slug>"' % kind, rel(root, path)))
            continue
        if nid in nodes:
            findings.append(Finding("duplicate-id", "error", "%s is defined twice" % nid,
                                    rel(root, path)))
            continue
        nodes[nid] = Node(nid, kind, path, data, body)
    return nodes, findings


def config(root):
    path = os.path.join(root, "flow.toml")
    if not os.path.exists(path):
        return {}
    with open(path, "rb") as handle:
        return tomllib.load(handle)


def resolve(root, cfg, entry):
    """Split `repo:glob` into (repo name, checkout, glob). bare glob = the root."""
    if ":" in entry:
        name, pattern = entry.split(":", 1)
        base = (cfg.get("repos") or {}).get(name)
        if base is None:
            return None, None, entry
        return name, os.path.normpath(os.path.join(root, base)), pattern
    return "home", root, entry


def expand(root, cfg, entry):
    _, repo, pattern = resolve(root, cfg, entry)
    if repo is None:
        return []
    full = os.path.join(repo, pattern)
    if globmod.has_magic(pattern):
        return sorted(p for p in globmod.glob(full, recursive=True) if os.path.isfile(p))
    if os.path.isdir(full):
        return sorted(os.path.join(base, name) for base, _, names in os.walk(full) for name in names)
    return [full] if os.path.isfile(full) else []


def git(repo, *args):
    proc = subprocess.run(["git", "-C", repo, *args], capture_output=True, text=True)
    return proc.stdout.strip() if proc.returncode == 0 else None


def toplevel(repo):
    """git reports diff paths from the repository root, which a sub-checkout is not."""
    return git(repo, "rev-parse", "--show-toplevel") or repo


def refs(node, kind, field):
    return [v for v in (node.data.get(field) or []) if isinstance(v, str) and v.startswith(kind + ":")]


def dangling(nodes, found, node, kind, field, code, level="error"):
    for ref in refs(node, kind, field):
        if ref not in nodes:
            found.append(Finding(code, level, "%s names missing %s" % (node.id, ref),
                                 node.path, node.id))


def pins(root, nodes, found, node, field="principles"):
    for ref, sha in (node.data.get(field) or {}).items():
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


def structural(root, nodes):
    found = []
    for node in nodes.values():
        if node.kind == "design":
            if not node.data.get("scope"):
                found.append(Finding("design-unscoped", "error",
                                     "no scope: drift cannot be detected", node.path, node.id))
            if not node.data.get("principles"):
                found.append(Finding("principle-unpinned", "warn",
                                     "design pins no principle", node.path, node.id))
            pins(root, nodes, found, node)
            dangling(nodes, found, node, "decision", "decisions", "dangling-ref")
            for claim in node.data.get("claims") or []:
                cid = claim.get("id", "?")
                check = claim.get("check") or {}
                if check.get("kind") not in CHECK_KINDS:
                    found.append(Finding("claim-uncheckable", "error",
                                         "claim %s has no known check kind" % cid,
                                         node.path, node.id))
                elif check["kind"] == "judgement" and not check.get("evidence"):
                    found.append(Finding("claim-unproven", "warn",
                                         "claim %s is judgement with no evidence" % cid,
                                         node.path, node.id))
                elif check["kind"] == "grep" and not check.get("pattern"):
                    found.append(Finding("claim-uncheckable", "error",
                                         "claim %s has no pattern" % cid, node.path, node.id))
        if node.kind == "decision":
            pins(root, nodes, found, node)
            dangling(nodes, found, node, "design", "affects", "dangling-ref")
            dangling(nodes, found, node, "decision", "supersedes", "dangling-ref")
            if node.data.get("status") not in DECISION_STATUSES:
                found.append(Finding("bad-status", "error", "unknown decision status %r"
                                     % node.data.get("status"), node.path, node.id))
            if node.data.get("status") == "accepted" and not node.data.get("affects"):
                found.append(Finding("decision-unscoped", "warn",
                                     "accepted decision names no design it affects",
                                     node.path, node.id))
        if node.kind == "feature":
            pins(root, nodes, found, node)
            if not node.data.get("targets"):
                found.append(Finding("feature-no-target", "error",
                                     "no design target: the delta has nowhere to land",
                                     node.path, node.id))
            dangling(nodes, found, node, "design", "targets", "dangling-ref")
            if node.data.get("status") not in FEATURE_STATUSES:
                found.append(Finding("bad-status", "error", "unknown feature status",
                                     node.path, node.id))
        if node.kind == "task":
            dangling(nodes, found, node, "feature", "feature", "dangling-ref")
    return found


def run_check(root, cfg, check):
    kind = check.get("kind")
    if kind == "grep":
        pattern = check.get("pattern", "")
        expect = check.get("expect", "present")
        paths = expand(root, cfg, check.get("path", ""))
        if not paths:
            return False, "no file matches %s" % check.get("path")
        hit = any(re.search(pattern, read(p), re.MULTILINE) for p in paths)
        return (hit if expect == "present" else not hit), \
            "%s %s in %s" % (pattern, expect, check.get("path"))
    if kind == "file":
        return bool(expand(root, cfg, check.get("path", ""))), "exists %s" % check.get("path")
    if kind == "cmd":
        proc = subprocess.run(shlex.split(check.get("run", "true")), cwd=root,
                              capture_output=True, text=True)
        return proc.returncode == 0, "exit %d: %s" % (proc.returncode, check.get("run"))
    if kind == "judgement":
        return bool(check.get("evidence")), "judgement: %s" % str(check.get("evidence"))[:60]
    return False, "unknown check kind %r" % kind


def verify(root, cfg, nodes):
    results = []
    for node in nodes.values():
        if node.kind != "design":
            continue
        for claim in node.data.get("claims") or []:
            ok, detail = run_check(root, cfg, claim.get("check") or {})
            results.append((node, claim.get("id", "?"), ok, detail))
    return results


def changed_since(root, cfg, design):
    """(commits per repo, files that moved in scope since each was verified)."""
    commits = (design.data.get("verified") or {}).get("commits") or {}
    changed = []
    for entry in design.data.get("scope") or []:
        name, repo, pattern = resolve(root, cfg, entry)
        commit = commits.get(name)
        if repo is None or not commit:
            continue
        out = git(repo, "diff", "--name-only", commit, "--", pattern)
        top = toplevel(repo)
        changed += [os.path.join(top, name) for name in (out or "").splitlines()]
    return commits, changed


def claimed(root, cfg, design):
    paths = set()
    for claim in design.data.get("claims") or []:
        entry = (claim.get("check") or {}).get("path")
        if entry:
            paths.update(os.path.realpath(p) for p in expand(root, cfg, entry))
    return paths


def dream(root, cfg, nodes):
    found = structural(root, nodes)
    claims = verify(root, cfg, nodes)

    for node, cid, ok, detail in claims:
        if not ok:
            found.append(Finding("claim-false", "error", "claim %s false: %s" % (cid, detail),
                                 node.path, node.id))

    for design in [n for n in nodes.values() if n.kind == "design"]:
        commits, changed = changed_since(root, cfg, design)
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
        for path in changed:
            if os.path.realpath(path) not in covered:
                found.append(Finding("uncovered-change", "warn",
                                     "%s is in scope but no claim covers it"
                                     % rel(root, path), design.path, design.id))
        for feature in [n for n in nodes.values() if n.kind == "feature"
                        and design.id in (n.data.get("targets") or [])
                        and n.data.get("status") == "done"]:
            lands = feature.data.get("lands") or {}
            if not lands:
                found.append(Finding(
                    "feature-done-unlanded", "error",
                    "%s is done with no `lands` entry: the delta never reached the design"
                    % feature.id, feature.path, feature.id))
                continue
            for claim_ref in lands.get("claims") or []:
                target, _, claim_id = str(claim_ref).partition("#")
                node = nodes.get(target)
                ids = [c.get("id") for c in (node.data.get("claims") or [])] if node else []
                if claim_id not in ids:
                    found.append(Finding(
                        "feature-done-unlanded", "error",
                        "%s says it landed %s, which %s does not declare"
                        % (feature.id, claim_ref, target), feature.path, feature.id))
            for decision_id in lands.get("decisions") or []:
                if decision_id not in (design.data.get("decisions") or []):
                    found.append(Finding(
                        "feature-done-unlanded", "error",
                        "%s says it landed %s, which %s does not cite"
                        % (feature.id, decision_id, design.id), feature.path, feature.id))

    for decision in [n for n in nodes.values() if n.kind == "decision"]:
        if decision.data.get("status") != "accepted":
            continue
        for design_id in refs(decision, "design", "affects"):
            design = nodes.get(design_id)
            if design and decision.id not in (design.data.get("decisions") or []):
                found.append(Finding(
                    "decision-unlanded", "error",
                    "%s is accepted but %s does not cite it" % (decision.id, design_id),
                    decision.path, decision.id))

    # A landed feature and a superseded decision are context an agent must read
    # and no longer needs: the pass deletes them and git keeps the audit.
    for feature in [n for n in nodes.values() if n.kind == "feature"]:
        if feature.data.get("status") == "abandoned":
            found.append(Finding("feature-prunable", "warn",
                                 "abandoned: delete it, git keeps the record",
                                 feature.path, feature.id))
        if feature.data.get("status") == "done":
            lands = feature.data.get("lands") or {}
            resolved = True
            for claim_ref in lands.get("claims") or []:
                target, _, claim_id = str(claim_ref).partition("#")
                node = nodes.get(target)
                ids = [c.get("id") for c in (node.data.get("claims") or [])] if node else []
                resolved = resolved and claim_id in ids
            for decision_id in lands.get("decisions") or []:
                resolved = resolved and any(
                    decision_id in (nodes.get(d, Node("", "", "", {}, "")).data.get("decisions") or [])
                    for d in [n.id for n in nodes.values() if n.kind == "design"])
            if lands and resolved:
                found.append(Finding("feature-prunable", "warn",
                                     "done and landed: delete it, git keeps the record",
                                     feature.path, feature.id))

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
        print("%-5s %-22s %s  [%s]" % (item.level, item.code, item.message, item.node or item.path))


def stamp(root, cfg, nodes, claims):
    per_design = {}
    for node, _, ok, _ in claims:
        per_design.setdefault(node.id, []).append(ok)
    today = datetime.date.today().isoformat()
    stamped = []
    for node in nodes.values():
        oks = per_design.get(node.id)
        if node.kind != "design" or not oks or not all(oks):
            continue
        heads = {}
        for entry in node.data.get("scope") or []:
            name, repo, _ = resolve(root, cfg, entry)
            head = git(repo, "rev-parse", "--short", "HEAD") if repo else None
            if name and head:
                heads[name] = head
        table = "{ " + ", ".join('"%s" = "%s"' % (k, v) for k, v in sorted(heads.items())) + " }"
        with open(node.path, encoding="utf-8") as handle:
            text = handle.read()
        new = re.sub(r"(?m)^verified = .*$",
                     'verified = { at = "%s", commits = %s }' % (today, table), text, count=1)
        if new != text:
            with open(node.path, "w", encoding="utf-8") as handle:
                handle.write(new)
            stamped.append(node.id)
    return stamped


def main(argv=None):
    parser = argparse.ArgumentParser(prog="flow")
    parser.add_argument("--root", default=".")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("check")
    ver = sub.add_parser("verify")
    ver.add_argument("--stamp", action="store_true")
    drm = sub.add_parser("dream")
    drm.add_argument("--message", action="store_true",
                     help="print the one-line commit subject that records this pass")
    sub.add_parser("status")
    args = parser.parse_args(argv)
    root = os.path.abspath(args.root)
    cfg = config(root)
    nodes, parse_findings = load(root)

    if args.command == "check":
        found = parse_findings + structural(root, nodes)
        print_findings(found)
        print("\n%d findings, %d nodes" % (len(found), len(nodes)))
        return 1 if any(f.level == "error" for f in found) else 0

    if args.command == "verify":
        claims = verify(root, cfg, nodes)
        for node, cid, ok, detail in claims:
            print("%-4s %-12s %s" % ("ok" if ok else "FAIL", cid, detail))
        if args.stamp:
            touched = stamp(root, cfg, nodes, claims)
            print("\nstamped: %s" % (", ".join(touched) if touched else "none"))
        return 0 if all(ok for _, _, ok, _ in claims) else 1

    if args.command == "dream":
        found, claims = dream(root, cfg, nodes)
        found = parse_findings + found
        print_findings(found)
        passed = sum(1 for _, _, ok, _ in claims if ok)
        print("\ndrift %d: %s" % (len(found), counts(found)))
        print("claims %d/%d hold" % (passed, len(claims)))
        if args.message:
            prune = counts(found).get("feature-prunable", 0)
            print("dream: %d findings, %d prunable, %d/%d claims hold"
                  % (len(found), prune, passed, len(claims)))
        return 1 if any(f.level == "error" for f in found) else 0

    if args.command == "status":
        for node in nodes.values():
            if node.kind == "design":
                verified = node.data.get("verified") or {}
                print("%-26s %2d claims  verified %-10s %s"
                      % (node.id, len(node.data.get("claims") or []),
                         verified.get("at", "never"),
                         ", ".join("%s@%s" % (k, v) for k, v in
                                   (verified.get("commits") or {}).items())))
            if node.kind == "feature":
                print("%-26s %-6s -> %s" % (node.id, node.data.get("status"),
                                            ", ".join(node.data.get("targets") or [])))
        return 0
    return 2


if __name__ == "__main__":
    sys.exit(main())
