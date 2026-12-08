#!/usr/bin/env python3
"""sdlc - the single command surface.

Tree commands live here; issue-backed commands still live in sdlc_issues until
their backends move, and are imported lazily on the branch that reaches them.
"""
from __future__ import annotations

import argparse
import json
import sys

import sdlc_check

DELEGATED = (
    "new", "task", "approve", "review", "comment", "complete", "cancel",
    "tui", "rank",
)


class CliError(Exception):
    pass


def cmd_check(args):
    return sdlc_check.main(["--root", args.root, "check"])


def cmd_verify(args):
    argv = ["--root", args.root, "verify"]
    if args.stamp:
        argv.append("--stamp")
    return sdlc_check.main(argv)


def cmd_dream(args):
    argv = ["--root", args.root, "dream"]
    if args.message:
        argv.append("--message")
    return sdlc_check.main(argv)


def cmd_list(args):
    from sdlc_issues import (
        approval_state, clean, display_status, feature_issues, labels_of,
        one_line, path_row, repo_names, selected_repo, summary,
        tree_approval_state, tree_root,
    )

    repo = selected_repo(args)
    if repo is None:
        root = tree_root()
        nodes, _ = sdlc_check.load(root)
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
    from sdlc_issues import (
        clean, comment_author, comment_date, one_line, resolve_feature,
        resolve_tree_feature, selected_repo, tree_approval_at,
        tree_approval_state, tree_feature_tasks, tree_targets, tree_task_index,
        tree_task_record, tree_root, tui_state_task_status,
    )

    repo = selected_repo(args)
    if repo is None:
        root = tree_root()
        _, feature = resolve_tree_feature(args.feature, root)
        nodes, _ = sdlc_check.load(root)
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
    from sdlc_issues import (
        approval_state, clean, comment_author, comment_date, labels_of,
        one_line, open_blockers, task_counts, task_state,
    )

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
    from sdlc_issues import (
        TUI_STATE_TERMINAL, one_line, tree_approval_at, tree_approval_state,
        tree_targets, tree_task_record, tui_state_task_status,
    )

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
    from sdlc_issues import (
        GH, resolve_number, resolve_tree_feature, selected_repo, sub_tasks,
        tree_feature_tasks, tree_root, tree_task_index,
    )

    repo = selected_repo(args)
    if repo is None:
        root = tree_root()
        _, feature = resolve_tree_feature(args.feature, root)
        nodes, _ = sdlc_check.load(root)
        print("\n".join(tree_status_lines(
            feature, tree_feature_tasks(feature, nodes), tree_task_index(nodes))))
        return
    feature = GH.feature_graph(repo, resolve_number(repo, args.feature))
    tasks = sub_tasks(repo, feature)
    print("\n".join(status_lines(feature, tasks)))


def cmd_next(args):
    from sdlc_issues import (
        GH, TUI_STATE_TERMINAL, acceptance_problems, approval_state,
        feature_issues, next_number, one_line, open_blockers, resolve_number,
        resolve_tree_feature, selected_repo, sub_tasks, task_state,
        tree_acceptance_errors, tree_approval_state, tree_feature_tasks,
        tree_root, tree_task_index, tree_task_record, tui_state_task_status,
    )

    repo = selected_repo(args)
    if repo is None:
        root = tree_root()
        nodes, _ = sdlc_check.load(root)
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


def feature_arg(parser, required=True, help_text="issue number or title substring"):
    parser.add_argument("feature", nargs=None if required else "?", help=help_text)


def build_parser():
    parser = argparse.ArgumentParser(
        prog="sdlc",
        description="SDLC control plane over the state tree and GitHub Issues.",
    )
    parser.add_argument("--root", default=".")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("check", help="report findings in the state tree")
    p.add_argument("--root", default=argparse.SUPPRESS)
    p.add_argument("--features", action="store_true",
                   help="check open GitHub features for acceptance criteria instead")
    p.add_argument("--repo", help="registry repo for --features (default $SDLC_REPO)")
    p.set_defaults(fn=cmd_check)

    p = sub.add_parser("verify", help="run claims against the world")
    p.add_argument("--root", default=argparse.SUPPRESS)
    p.add_argument("--stamp", action="store_true")
    p.set_defaults(fn=cmd_verify)

    p = sub.add_parser("dream", help="reconcile the projection with the world")
    p.add_argument("--root", default=argparse.SUPPRESS)
    p.add_argument("--message", action="store_true",
                   help="print the one-line commit subject that records this pass")
    p.set_defaults(fn=cmd_dream)

    p = sub.add_parser("status", help="approval and task state of a feature")
    feature_arg(p)
    p.add_argument("--repo", help="registry repo; forces the GitHub path")
    p.set_defaults(fn=cmd_status)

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

    p = sub.add_parser("next", help="print the next ready task (state tree: first feature by id)")
    feature_arg(p, required=False)
    p.add_argument("--repo", help="registry repo; forces the GitHub path")
    p.set_defaults(fn=cmd_next)

    for name, help_text in (
        ("new", "create a feature issue"),
        ("task", "manage task sub-issues"),
        ("approve", "record human approval of the design"),
        ("review", "review a feature body in revdiff and post the notes"),
        ("comment", "comment on a feature in $EDITOR"),
        ("complete", "close a feature as done"),
        ("cancel", "close a feature as canceled"),
        ("tui", "open the persistent fzf dashboard"),
        ("rank", "rank active features by metadata"),
    ):
        sub.add_parser(name, help=help_text)

    return parser


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv[:1] == ["_tui"] or (argv and argv[0] in DELEGATED):
        import sdlc_issues
        return sdlc_issues.main(argv)
    if argv and argv[0] == "check" and ("--features" in argv or "--repo" in argv):
        import sdlc_issues
        return sdlc_issues.main(argv)
    args = build_parser().parse_args(argv or ["--help"])
    try:
        return args.fn(args) or 0
    except Exception as exc:
        if isinstance(exc, (CliError, sdlc_check.CheckError)):
            sys.stderr.write("%s\n" % exc)
            return 1
        raise


if __name__ == "__main__":
    sys.exit(main())
