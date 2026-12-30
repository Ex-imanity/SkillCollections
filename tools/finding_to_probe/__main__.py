"""Optional CAR routing and the three supervised, offline phases."""
import argparse
import json
import os
import subprocess
from xml.etree.ElementTree import ParseError

from . import core, inputs
from .files import Blocked, absolute, load, require, separate


def main():
    parser = argparse.ArgumentParser(allow_abbrev=False)
    commands = parser.add_subparsers(dest="action", required=True)
    for action in ("route", "freeze", "verify-red", "verify-green"):
        task = commands.add_parser(action, allow_abbrev=False)
        task.add_argument("--work-dir", required=True)
        if action == "route":
            task.add_argument("--summary", required=True)
            task.add_argument("--reason", choices=("eligible", *inputs.SKIPS, *inputs.BLOCKS), required=True)
        elif action == "freeze":
            task.add_argument("--spec", required=True)
            task.add_argument("--register-sha256", required=True)
        else:
            task.add_argument("--spec-sha256", required=True)
            task.add_argument("--freeze-sha256", required=True)
        if action == "verify-green":
            task.add_argument("--candidate-dir", required=True)
            task.add_argument("--red-receipt-sha256", required=True)
    args = parser.parse_args()
    os.umask(0o077)
    try:
        work = absolute(args.work_dir)
        if args.action == "route":
            source = absolute(args.summary)
            separate(work, source)
        elif args.action == "freeze":
            source = absolute(args.spec)
            spec = load(source)
            inputs.schema("spec", spec)
            separate(work, inputs.base_path(spec), source)
            for item in spec["test_files"]:
                separate(work, absolute(item["source"]))
        else:
            require(work.is_dir(), "missing_freeze")
            if args.action == "verify-green":
                separate(work, absolute(args.candidate_dir))
        with core.locked(work):
            if args.action == "route":
                result = inputs.route(work, source, args.reason)
            elif args.action == "freeze":
                result = inputs.freeze(work, source, args.register_sha256)
            elif args.action == "verify-red":
                result = core.verify(work, args.spec_sha256, args.freeze_sha256)
            else:
                result = core.verify(work, args.spec_sha256, args.freeze_sha256,
                                     absolute(args.candidate_dir), args.red_receipt_sha256)
    except Blocked as exc:
        result = dict(status="BLOCKED", reasons=[str(exc)])
    except (ValueError, OSError, KeyError, TypeError, subprocess.SubprocessError,
            ParseError, RecursionError) as exc:
        result = dict(status="BLOCKED", reasons=[type(exc).__name__])
    print(json.dumps(result, ensure_ascii=False))
    return {"SELECTED": 0, "SKIPPED": 0, "PASS": 0, "FAIL": 1, "BLOCKED": 2}[result["status"]]


if __name__ == "__main__":
    raise SystemExit(main())
