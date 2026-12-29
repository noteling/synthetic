"""Synthetics test package.

The suite must behave the same wherever it is launched. An employee session exports
SYNTHETICS_SESSION_RUN and SYNTHETICS_HOME (brain.py), and any process under a launchd job
(a worker, or a suite started from one) inherits XPC_SERVICE_NAME. The product reads all three:
the first two make a CLI call act as that session (authority.actor, owner gates), the third is the
label a runtime restart kickstarts (cli.py serve). Clear them once, when the package is imported,
so no test acts as a real session or names a real launchd job. Tests that need one set it themselves.
"""
import os
import socketserver

SESSION_VARIABLES = ("SYNTHETICS_SESSION_RUN", "SYNTHETICS_HOME", "XPC_SERVICE_NAME")

for _name in SESSION_VARIABLES:
    os.environ.pop(_name, None)

# shutdown() waits until serve_forever() looks again, by default every 0.5 s. Hundreds of tests stop a server.
socketserver.BaseServer.serve_forever.__defaults__ = (0.02,)


def load_tests(loader, standard_tests, pattern):
    """Discover the package as usual, then run the launchd guard last (tests/launchguard.py)."""
    from tests import launchguard
    launchguard.BEFORE = launchguard.snapshot()
    standard_tests.addTests(loader.discover(start_dir=os.path.dirname(__file__), pattern=pattern or "test*.py"))
    standard_tests.addTest(launchguard.GuardTest("test_suite_left_no_new_launchd_jobs"))
    return standard_tests
