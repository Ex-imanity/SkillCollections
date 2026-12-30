"""Isolated pytest process. Only JSON observations leave its private temp directory."""
import hashlib
import json
from pathlib import Path
import re
import sys


def observe(config, collect, output):
    import pytest
    from _pytest.junitxml import mangle_test_address

    probes = {p["nodeid"]: p["expected_red"] for p in config["probes"]}
    data = dict(nodes=[], events=[], reports=[], deselected=0, collection_errors=0, origin_ok=True)

    class Observer:
        def pytest_collection_finish(self, session):
            for item in session.items:
                names = mangle_test_address(item.nodeid)
                data["nodes"].append([item.nodeid, ".".join(names[:-1]), names[-1]])

        def pytest_deselected(self, items):
            data["deselected"] += len(items)

        def pytest_collectreport(self, report):
            if not report.passed:
                data["collection_errors"] += 1

        @pytest.hookimpl(wrapper=True, tryfirst=True)
        def pytest_runtest_makereport(self, item, call):
            report = yield
            info = call.excinfo
            event = dict(nodeid=item.nodeid, when=call.when, outcome=report.outcome,
                         wasxfail=hasattr(report, "wasxfail") or item.get_closest_marker("xfail") is not None,
                         exc_type=None, message_sha256=None, test_line=None, matched=False)
            if info is not None:
                exc = info.type
                if exc is AssertionError:
                    event["exc_type"] = "AssertionError"
                elif exc is pytest.fail.Exception:
                    event["exc_type"] = "Failed"
                else:
                    event["exc_type"] = exc.__module__ + "." + exc.__qualname__
                text = re.sub(r"\x1b\[[0-9;]*m", "", str(info.value))
                message = " ".join(text.split())
                event["message_sha256"] = hashlib.sha256(message.encode()).hexdigest()
                for frame in reversed(info.traceback):
                    if Path(str(frame.path)).resolve() == item.path.resolve():
                        event["test_line"] = frame.lineno + 1
                        break
                expected = probes.get(item.nodeid)
                if not collect and expected and call.when == "call" and report.failed:
                    event["matched"] = (event["exc_type"] in expected["allowed_exc_types"]
                                        and event["test_line"] == expected["test_line"]
                                        and all(t in message for t in expected["message_contains_all"]))
            data["events"].append(event)
            return report

        def pytest_runtest_logreport(self, report):
            data["reports"].append([report.nodeid, report.when, report.outcome])

    root = Path.cwd()
    sys.path.insert(0, str(root))
    args = config["pytest_args"] + (["--collect-only"] if collect else ["--junitxml", str(output.with_suffix(".xml"))])
    code = pytest.main(args, plugins=[Observer()])
    # A same-name site package must never silently substitute for local Python code.
    for name, module in list(sys.modules.items()):
        file = getattr(module, "__file__", None)
        if not isinstance(file, str) or not file.endswith(".py"):
            continue
        # pytest can legitimately bind several local conftest.py files under one name.
        if Path(file).resolve().is_relative_to(root):
            continue
        path = root.joinpath(*name.split("."))
        for possible in (path.with_suffix(".py"), path / "__init__.py"):
            if possible.is_file():
                data["origin_ok"] = False
    data["exit"] = int(code)
    output.write_text(json.dumps(data), encoding="utf-8")
    return int(code)


if __name__ == "__main__":
    sys.exit(observe(json.load(sys.stdin), sys.argv[1] == "collect", Path(sys.argv[2])))
