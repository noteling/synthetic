"""One launchd interval. No user-supplied request IDs or execution paths."""
from . import steward_live as live, steward_runner as runner


def _dispatch(layout, action, perform):
    selection = live.decide(layout, action)
    if selection.get("status") == "idle":
        return None
    if selection.get("status") != "selected" or selection.get("audited") is not True:
        return selection
    return perform(layout, **selection["request"])


def tick(layout):
    """Recover under the service lock. START rechecks after reacquiring it.

    One effect at most. Retry one terminal enqueue even if the effect was
    refused or the owner stopped the service. Never rerun a spent request.
    """
    recovery = runner.recover(layout)
    if "error" in recovery or recovery.get("status") == "canary":
        return recovery
    effect = _dispatch(layout, "pick", runner.run)
    notice = _dispatch(layout, "retry", lambda install, **q: live.decide(install, "notify", **q))
    return dict(effect=effect, notice=notice)


def child_main(key, digest, pins, data):
    from . import steward_install
    layout = steward_install.layout(live._root(), pins, data)
    return runner._child(layout, id=key, review_digest=digest)
