"""Pytest plugin that emits structured per-test outcomes for fixed suites."""

import json


class FixedTestReportPlugin:
    def __init__(self):
        self.collected = []
        self.outcomes = {}

    def pytest_collection_finish(self, session):
        self.collected = [item.nodeid for item in session.items]

    def pytest_runtest_logreport(self, report):
        if report.outcome != "passed":
            self.outcomes[report.nodeid] = report.outcome.upper()
        elif report.when == "call":
            self.outcomes[report.nodeid] = report.outcome.upper()

    def pytest_sessionfinish(self, session, exitstatus):
        result = {
            "collected": self.collected,
            "results": [
                {
                    "nodeid": nodeid,
                    "outcome": self.outcomes.get(nodeid, "ERROR"),
                }
                for nodeid in self.collected
            ],
        }
        print("\nSANDBOX_FIXED_TEST_REPORT=" + json.dumps(result, sort_keys=True))


plugin = FixedTestReportPlugin()


def pytest_collection_finish(session):
    plugin.pytest_collection_finish(session)


def pytest_runtest_logreport(report):
    plugin.pytest_runtest_logreport(report)


def pytest_sessionfinish(session, exitstatus):
    plugin.pytest_sessionfinish(session, exitstatus)
