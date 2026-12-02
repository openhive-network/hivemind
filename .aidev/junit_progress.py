"""A pytest plugin keeping a junit report of a run up to date as each test ends.

    python3 -m pytest -p junit_progress --junit-progress=PATH ...

pytest writes --junitxml only when the session ends, so a run stopped from outside
(a suite's timeout killing it) leaves no report, and the gate records no case. With
this plugin PATH holds, at every moment, a case per test that has ended, with its
outcome and time, and the test running then as an erroring case naming when it
started: what a stopped run leaves is which tests passed and which one it was in.
Each write replaces PATH whole, so a kill mid-write leaves the previous report.
When pytest ends on its own, --junitxml has the whole run and PATH is removed, so
no case is reported twice.

The cases are named as pytest's junitxml names them (classname the dotted module
path, name the test with its parameters), so a test keeps its id in either report.
"""

from __future__ import annotations

import os
import time
from typing import Any
from xml.sax.saxutils import escape, quoteattr

import pytest

_OUTCOMES = ("passed", "skipped", "failed", "error")


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption(
        "--junit-progress",
        metavar="PATH",
        help="junit report rewritten as each test ends, removed when the run ends on its own",
    )


def pytest_configure(config: pytest.Config) -> None:
    path = config.getoption("junit_progress")
    if path:
        config.pluginmanager.register(_Progress(path), "junit_progress_writer")


def _case_name(nodeid: str) -> tuple[str, str]:
    """`nodeid`'s (classname, name) as pytest's junitxml writes them."""
    address, bracket, params = nodeid.partition("[")
    names = address.split("::")
    names[0] = names[0].replace("/", ".").removesuffix(".py")
    names[-1] += bracket + params
    return ".".join(names[:-1]), names[-1]


class _Progress:
    def __init__(self, path: str) -> None:
        self.path = os.path.abspath(path)
        self.cases: dict[str, dict[str, Any]] = {}
        self.running: tuple[str, str] | None = None

    def pytest_runtest_logstart(self, nodeid: str) -> None:
        self.running = (nodeid, time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))
        self.cases[nodeid] = {"outcome": "passed", "time": 0.0, "message": "", "text": ""}
        self._write()

    def pytest_runtest_logreport(self, report: pytest.TestReport) -> None:
        case = self.cases[report.nodeid]
        case["time"] += report.duration
        if report.passed:
            return
        if report.skipped:
            outcome = "skipped"
            longrepr = report.longrepr
            message = longrepr[2] if isinstance(longrepr, tuple) else str(longrepr)
        else:
            outcome = "failed" if report.when == "call" else "error"
            message = f"{report.when}: {report.head_line or report.nodeid}"
        if _OUTCOMES.index(outcome) > _OUTCOMES.index(case["outcome"]):
            case.update(outcome=outcome, message=message, text=report.longreprtext)

    def pytest_runtest_logfinish(self, nodeid: str) -> None:
        self.running = None
        self._write()

    def pytest_unconfigure(self) -> None:
        if os.path.exists(self.path):
            os.remove(self.path)

    def _write(self) -> None:
        cases = []
        for nodeid, case in self.cases.items():
            if self.running and self.running[0] == nodeid:
                message = f"still running when the run was stopped; it started at {self.running[1]}"
                case = dict(case, outcome="error", message=message, text="")
            cases.append((*_case_name(nodeid), case))
        body = []
        for classname, name, case in cases:
            head = f'<testcase classname={quoteattr(classname)} name={quoteattr(name)} time="{case["time"]:.3f}">'
            tag = {"skipped": "skipped", "failed": "failure", "error": "error"}.get(case["outcome"])
            if tag is None:
                body.append(f"{head}</testcase>")
            else:
                body.append(
                    f"{head}<{tag} message={quoteattr(case['message'])}>{escape(case['text'])}</{tag}></testcase>"
                )
        counts = {outcome: sum(1 for *_, case in cases if case["outcome"] == outcome) for outcome in _OUTCOMES}
        total = sum(case["time"] for *_, case in cases)
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        partial = f"{self.path}.{os.getpid()}.part"
        with open(partial, "w", encoding="utf-8") as handle:
            handle.write('<?xml version="1.0" encoding="UTF-8"?>\n')
            handle.write(
                f'<testsuites><testsuite name="pytest" tests="{len(cases)}" failures="{counts["failed"]}" '
                f'errors="{counts["error"]}" skipped="{counts["skipped"]}" time="{total:.3f}">\n'
            )
            handle.write("\n".join(body) + "\n</testsuite></testsuites>\n")
        os.replace(partial, self.path)
