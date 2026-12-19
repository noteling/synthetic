"""Admission to the old Desk protocol only. Not a trusted receiver.

Today's distribution explicitly ships legacy. A future protected installation
must pin its own runtime independently of all employee homes. Even a healthy
protected service would never authorize legacy Desk calls. This check cannot
isolate an employee-writable interpreter or confer authority on local rows.
"""
import synthetics

REFUSAL = "Use protected Desk."


def legacy():
    runtime = getattr(synthetics, "DESK_RUNTIME", None)
    return type(runtime) is str and runtime == "legacy"


def require_legacy():
    if not legacy():
        raise SystemExit(REFUSAL)
