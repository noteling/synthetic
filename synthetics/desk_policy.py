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


def require_adapter():
    if not legacy():
        from .store import ChannelError
        raise ChannelError("auth_failed", REFUSAL)


def check_channel(channel):
    """Retire the entire credential, including mixed and broad-prefix keys."""
    if not legacy() and (channel["id"] == "lookout-desk" or any(
            p.startswith("lookout:") or "lookout:".startswith(p) for p in channel["source_prefixes"])):
        require_adapter()
