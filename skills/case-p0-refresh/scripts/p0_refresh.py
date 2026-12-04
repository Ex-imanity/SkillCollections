"""Prepare and verify a P0 regression refresh with local JSON snapshots."""

import argparse
import json
import sys
from pathlib import Path

if __package__:
    from .publish import build_plan, next_action
    from .trees import (
        build_tree_from_markdown,
        check_mapping,
        check_readback,
        extract_points,
        find_children,
        read_snapshot,
        resources,
        walk,
    )
else:
    from publish import build_plan, next_action
    from trees import (
        build_tree_from_markdown,
        check_mapping,
        check_readback,
        extract_points,
        find_children,
        read_snapshot,
        resources,
        walk,
    )


def load(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def inventory(args) -> dict:
    if args.whole_baseline and args.baseline is None:
        raise ValueError("--whole-baseline requires --baseline")
    sources = ([args.baseline] if args.baseline else []) + args.snapshots
    result = {"sources": [], "candidates": {}}
    seen = set()
    for path in sources:
        snapshot = load(path)
        case_id, root = read_snapshot(snapshot)
        if case_id in seen:
            raise ValueError(f"caseId {case_id} occurs more than once")
        seen.add(case_id)
        whole_set = path == args.baseline and args.whole_baseline
        candidates = extract_points(snapshot, whole_set=whole_set)
        unclassified = []
        total_points = 0
        excluded = 0
        unmarked = 0
        for position, node in walk(root["children"]):
            labels, priority = resources(node), node["data"].get("priority")
            if "测试点" in labels:
                total_points += 1
                if priority is None:
                    unmarked += 1
                elif type(priority) is int and priority > 1:
                    excluded += 1
            elif type(priority) is int and priority == 1:
                unclassified.append(position)
        result["sources"].append({
            "caseId": case_id, "file": str(path), "baseline": path == args.baseline,
            "counts": {
                "totalTestPoints": total_points,
                "candidates": len(candidates),
                "markedNonP0": excluded,
                "unmarkedTestPoints": unmarked,
            },
            "unclassifiedP0Paths": unclassified,
        })
        result["candidates"].update(candidates)
    return result


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    extract = commands.add_parser("extract", help="inventory explicit P0 test points and optional baseline")
    extract.add_argument("snapshots", type=Path, nargs="*")
    extract.add_argument("--baseline", type=Path)
    extract.add_argument("--whole-baseline", action="store_true")

    build_tree = commands.add_parser("build-tree", help="convert a full.md review draft into a P0 node-tree.json")
    build_tree.add_argument("markdown", type=Path)
    build_tree.add_argument("--meta", type=Path, help="optional JSON metadata keyed by test point path")

    check = commands.add_parser("check", help="check the intended P0 tree and source dispositions")
    check.add_argument("inventory", type=Path)
    check.add_argument("tree", type=Path)
    check.add_argument("mapping", type=Path)
    check.add_argument("--allow-local-supplements", action="store_true",
                       help="include local supplements explicitly approved for this round")

    verify = commands.add_parser("verify", help="compare an intended full tree or branch to a readback")
    verify.add_argument("tree", type=Path)
    verify.add_argument("snapshot", type=Path)
    verify.add_argument("--parent-id", help="verify only the children under a specific parent node ID")

    plan = commands.add_parser("plan", help="preview a new-case, append, or in-place writeback")
    plan.add_argument("mode", choices=("new", "append", "update"))
    plan.add_argument("snapshot", type=Path)
    plan.add_argument("tree", type=Path)
    scope = plan.add_mutually_exclusive_group()
    scope.add_argument("--parent-id")
    scope.add_argument("--root", action="store_true")

    pending = commands.add_parser("next", help="reconcile a fresh readback against the approved writeback")
    pending.add_argument("plan", type=Path)
    pending.add_argument("snapshot", type=Path)
    pending.add_argument("--approved", required=True)
    pending.add_argument("--after-action", type=Path, help="saved action already sent to Banshan")

    args = parser.parse_args(argv)
    try:
        if args.action == "extract":
            if not (args.snapshots or args.baseline):
                raise ValueError("provide at least one case snapshot")
            result = inventory(args)
        elif args.action == "build-tree":
            meta = load(args.meta) if args.meta else None
            result = build_tree_from_markdown(args.markdown.read_text(encoding="utf-8"), meta=meta)
        elif args.action == "check":
            result = check_mapping(load(args.inventory)["candidates"], load(args.tree), load(args.mapping),
                                   allow_local_supplements=args.allow_local_supplements)
        elif args.action == "verify":
            _, root = read_snapshot(load(args.snapshot))
            result = check_readback(load(args.tree), find_children(root, args.parent_id))
        elif args.action == "plan":
            if args.mode != "new" and not (args.root or args.parent_id):
                raise ValueError("choose --parent-id or --root for append and update")
            result = build_plan(args.mode, load(args.snapshot), load(args.tree), args.parent_id)
        else:
            after_action = load(args.after_action) if args.after_action else None
            if args.after_action and not isinstance(after_action, dict):
                raise ValueError("after-action file must contain an action object")
            result = next_action(load(args.plan), load(args.snapshot), args.approved,
                                 after_action=after_action)
    except (ValueError, OSError, KeyError, TypeError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
