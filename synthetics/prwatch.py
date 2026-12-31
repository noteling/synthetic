"""#178: look at one GitHub pull request with `gh`, and wait until something about it changes (docs/jobs.md).

A program of its own: it never opens the Store and imports nothing from the engine, and nothing else in the engine calls
GitHub. `synthetics job watch-pr` runs `look` once and then `wait` as a detached job, whose end wakes the work.

    python -m synthetics.prwatch look OWNER/REPO#N
    python -m synthetics.prwatch wait OWNER/REPO#N --for review,checks --seen JSON [--every SECONDS]

`look` prints one JSON line. `wait` looks every --every seconds and ends with 0 when the pull request differs from
--seen in a way that was asked for (a merge or a close always counts), or with 3 when it can't look any more. It prints
only fixed words, counts, commit IDs and login names: never a title, a comment or a check's name, because its last
lines reach the employee as an input.
"""

import argparse
import json
import os
import re
import subprocess
import sys
import time

WANTS = ("review", "checks", "commits")
FIELDS = "state,headRefOid,mergeCommit,reviewDecision,reviews,statusCheckRollup"
REF = re.compile(r"(?:([A-Za-z0-9][A-Za-z0-9.-]{0,99}\.[A-Za-z]{2,20})/)?"      # another GitHub host, optional
                 r"([A-Za-z0-9][A-Za-z0-9_-]{0,99})/([A-Za-z0-9_.-]{1,100})#([1-9][0-9]{0,8})")
COMMIT = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")
LOGIN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,98}(?:\[bot\])?")
DECISIONS = ("APPROVED", "CHANGES_REQUESTED", "REVIEW_REQUIRED")
REVIEWS = ("APPROVED", "CHANGES_REQUESTED", "COMMENTED", "DISMISSED")
GOOD = ("SUCCESS", "NEUTRAL", "SKIPPED")
EVERY = 300
SETTLE = 60             # finished checks are looked at once more after this, in case another one was still to start
SLOWEST = 3600
GH_TIMEOUT = 60
HARD = ("no_gh", "login", "not_found")   # only a person can end these
HARD_LOOKS = 3
SOFT_SECONDS = 24 * 3600                 # network, GitHub trouble, rate limits: keep trying this long


class LookError(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code


def parse_ref(text):
    found = REF.fullmatch(text or "")
    if not found:
        raise ValueError("Name the pull request as OWNER/REPO#NUMBER (or HOST/OWNER/REPO#NUMBER).")
    host, owner, repo, number = found.groups()
    return "/".join(filter(None, (host, owner, repo))), number


def parse_wants(text):
    wants = [w.strip() for w in (text or "").split(",") if w.strip()]
    unknown = [w for w in wants if w not in WANTS]
    if unknown or not wants:
        raise ValueError("--for takes %s, separated by commas (a merge or a close always counts)." % ", ".join(WANTS))
    return [w for w in WANTS if w in wants]


def look(ref):
    """What matters about the pull request now. Raises LookError with a fixed code, never with gh's own words."""
    repo, number = parse_ref(ref)
    env = dict(os.environ, GH_PROMPT_DISABLED="1", GH_NO_UPDATE_NOTIFIER="1", NO_COLOR="1")
    try:
        done = subprocess.run(["gh", "pr", "view", number, "-R", repo, "--json", FIELDS], stdin=subprocess.DEVNULL,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env, timeout=GH_TIMEOUT)
    except subprocess.TimeoutExpired:
        raise LookError("timeout")
    except OSError:
        raise LookError("no_gh")
    if done.returncode:
        said = done.stderr.decode("utf-8", "replace").lower()
        if done.returncode == 4 or "http 401" in said:
            raise LookError("login")
        if "could not resolve to a" in said:
            raise LookError("not_found")
        raise LookError("rate_limited" if "rate limit" in said else "failed")
    try:
        return summary(json.loads(done.stdout.decode("utf-8")))
    except (ValueError, KeyError, TypeError, AttributeError):
        raise LookError("unreadable")


def summary(data):
    state, head = data["state"], data["headRefOid"]
    if state not in ("OPEN", "MERGED", "CLOSED") or not COMMIT.fullmatch(head):
        raise ValueError("unexpected answer")
    merge = (data.get("mergeCommit") or {}).get("oid")
    given = sorted((r for r in data["reviews"] or [] if r.get("submittedAt")),  # a draft review has no submittedAt
                   key=lambda r: r["submittedAt"])
    reviews = []
    for r in given:
        login = (r.get("author") or {}).get("login") or ""
        reviews.append([r.get("state") if r.get("state") in REVIEWS else "OTHER",
                        login if LOGIN.fullmatch(login) else "someone"])
    checks = dict(total=0, finished=0, failed=0)
    for c in data["statusCheckRollup"] or []:
        result = (c.get("conclusion") if c.get("status") == "COMPLETED" else None) if "status" in c else c["state"]
        checks["total"] += 1
        if result and result not in ("PENDING", "EXPECTED"):
            checks["finished"] += 1
            checks["failed"] += result not in GOOD
    decision = data.get("reviewDecision") or ""
    return dict(state=state, head=head, merge=merge if merge and COMMIT.fullmatch(merge) else None,
                decision=decision if decision in DECISIONS else "", reviews=reviews, checks=checks)


def seen(now):
    """The part `wait` compares with: small enough for a command line."""
    return dict(state=now["state"], head=now["head"], decision=now["decision"], reviews=len(now["reviews"]),
                checks=now["checks"])


def checks_done(now):
    return 0 < now["checks"]["total"] == now["checks"]["finished"]


def describe_checks(checks):
    if not checks["total"]:
        return "no checks on this commit"
    if checks["finished"] < checks["total"]:
        return "checks: %d of %d finished" % (checks["finished"], checks["total"])
    return "checks finished: %d, %s" % (checks["total"], "%d not successful" % checks["failed"]
                                        if checks["failed"] else "none failed")


def describe(now):
    count = now["reviews"] if isinstance(now["reviews"], int) else len(now["reviews"])
    return "%s, head %s, review decision %s, %d review%s, %s" % (
        now["state"].lower(), now["head"], now["decision"] or "none", count, "" if count == 1 else "s",
        describe_checks(now["checks"]))


def changes(before, now, wants):
    """Plain sentences for what changed; checks are judged by `wait`, which has to see them finished twice."""
    if now["state"] == "MERGED":
        return ["merged" + (" as %s" % now["merge"] if now["merge"] else "")]
    if now["state"] == "CLOSED":
        return ["closed without a merge"]
    out = []
    if "commits" in wants and now["head"] != before["head"]:
        out.append("new commits")
    if "review" in wants:
        new = now["reviews"][before["reviews"]:]
        if new:
            out.append("new review: " + ", ".join("%s by %s" % tuple(r) for r in new[-5:])
                       + (" (%d in all)" % len(new) if len(new) > 5 else ""))
        if now["decision"] != before["decision"]:
            out.append("review decision changed to %s" % (now["decision"] or "none"))
    return out


def wait(ref, wants, before, every=EVERY, clock=time.monotonic, sleep=time.sleep, say=print, look=look):
    armed = not checks_done(before)     # checks that were finished from the start are no news
    finished = None                     # (head, number of checks) seen finished once
    failing, hard, delay = None, 0, every
    head = before["head"]
    while True:
        sleep(delay)
        try:
            now = look(ref)
        except LookError as exc:
            if failing is None:
                failing, hard = clock(), 0
            hard += exc.code in HARD
            say("can't look: %s" % exc.code)
            if (exc.code in HARD and hard >= HARD_LOOKS) or clock() - failing >= SOFT_SECONDS:
                say("PR %s: GAVE UP, nothing is watching it now. %s" % (
                    ref, HELP.get(exc.code) or "GitHub couldn't be asked for a whole day (last: %s)." % exc.code))
                return 3
            delay = every if exc.code in HARD else min(max(delay, every) * 2, SLOWEST)
            continue
        failing, delay = None, every
        news = changes(before, now, wants)
        done = checks_done(now)
        if not done or now["head"] != head:
            armed = True
        head = now["head"]
        if "checks" in wants and done and armed:
            mark = (now["head"], now["checks"]["total"])
            if finished == mark:
                news.append(describe_checks(now["checks"]))
            else:
                finished, delay = mark, min(every, SETTLE)
        else:
            finished = None
        if news:
            say("PR %s: %s.\nWas: %s.\nNow: %s." % (ref, "; ".join(news), describe(before), describe(now)))
            return 0


HELP = {
    "no_gh": "The GitHub command line tool (gh) isn't installed or isn't on the PATH.",
    "login": "gh isn't logged in to GitHub here, or its login ran out (gh auth status).",
    "not_found": "GitHub shows no such pull request to the account gh is logged in with.",
}


def main(argv=None):
    parser = argparse.ArgumentParser(prog="python -m synthetics.prwatch")
    sub = parser.add_subparsers(dest="command", required=True)
    a = sub.add_parser("look")
    a.add_argument("ref")
    b = sub.add_parser("wait")
    b.add_argument("ref")
    b.add_argument("--for", dest="wants", required=True)
    b.add_argument("--seen", required=True)
    b.add_argument("--every", type=float, default=EVERY)
    args = parser.parse_args(argv)
    try:
        parse_ref(args.ref)
        if args.command == "look":
            print(json.dumps(look(args.ref), sort_keys=True))
            return 0
        return wait(args.ref, parse_wants(args.wants), json.loads(args.seen), args.every,
                    say=lambda text: print(text, flush=True))
    except LookError as exc:
        print(json.dumps({"error": exc.code}))
        return 3
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
