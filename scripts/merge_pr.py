#!/usr/bin/env python3
"""Merge one reviewed pull request into main with a merge commit.

    python3 scripts/merge_pr.py OWNER/REPO PR COMMIT --name NAME --email ADDRESS [--push]

COMMIT is the full commit the reviewer approved. Without --push nothing leaves this computer: the merge is
made in a temporary clone, shown and thrown away. With --push it's made again on the main of that moment,
pushed once, never with force, and main is read back.

It stops when the pull request isn't open for main, its head isn't COMMIT, the merge conflicts, or main has
changed a file the pull request also changes. It does not check that anyone approved COMMIT.

Exit status: 0 prepared or merged, 1 stopped and nothing was merged, 3 the push was sent and its outcome isn't certain.
Needs git with SSH access to the repository, and `gh`, logged in.
"""

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile

NOREPLY = "@users.noreply.github.com"


class Stop(Exception):
    """Nothing was merged."""


class Unknown(Exception):
    """The push was sent and may have arrived."""


class Clone:
    def __init__(self, folder, name, email):
        self.folder = folder
        # A caller's GIT_DIR, GIT_INDEX_FILE and the like would aim these commands at another repository.
        local = subprocess.run(["git", "rev-parse", "--local-env-vars"], cwd=folder, stdout=subprocess.PIPE,
                               stderr=subprocess.DEVNULL, universal_newlines=True).stdout.split()
        self.env = {key: value for key, value in os.environ.items() if key not in local}
        # Given per command, so no git configuration changes and an identity set in the caller's shell doesn't win.
        self.env.update(GIT_AUTHOR_NAME=name, GIT_AUTHOR_EMAIL=email, GIT_COMMITTER_NAME=name,
                        GIT_COMMITTER_EMAIL=email, GIT_TERMINAL_PROMPT="0")

    def run(self, *command):
        try:
            return subprocess.run(command, cwd=self.folder, env=self.env, stdin=subprocess.DEVNULL,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding="utf-8",
                                  errors="surrogateescape")
        except FileNotFoundError:
            raise Stop("%s isn't installed or isn't on the PATH." % command[0])

    def out(self, *command):
        done = self.run(*command)
        if done.returncode:
            raise Stop("%s failed:\n%s" % (" ".join(command[:3]), (done.stderr or done.stdout).strip()))
        return done.stdout.strip()

    def git(self, *args):
        return self.out("git", *args)

    def changed(self, old, new):
        # Without rename detection a moved file counts under both its names.
        return {name for name in self.git("diff", "--name-only", "--no-renames", "-z", old, new).split("\0") if name}


def listed(names):
    return "\n".join("  " + name for name in sorted(names))


def pull_request(clone, repo, number):
    pull = json.loads(clone.out("gh", "pr", "view", str(number), "-R", repo, "--json",
                                "state,isDraft,baseRefName,headRefName,headRepositoryOwner,title"))
    if pull["state"] != "OPEN":
        raise Stop("#%d is %s." % (number, pull["state"].lower()))
    if pull["isDraft"]:
        raise Stop("#%d is a draft." % number)
    if pull["baseRefName"] != "main":
        raise Stop("#%d is meant for %s, not main. Merging it would bring that branch along."
                   % (number, pull["baseRefName"]))
    return pull


def check_overlap(clone, main, head, looked_at):
    """Compare what main and the pull request changed since they parted; stop where both changed a file."""
    bases = clone.git("merge-base", "--all", main, head).split()
    if head in bases:
        raise Stop("main already contains %s." % head)
    if main in bases:
        print("main hasn't moved since the branch left it.")
        return
    ours, theirs = set(), set()
    for base in bases:
        ours |= clone.changed(base, head)
        theirs |= clone.changed(base, main)
    both = ours & theirs
    if both and looked_at:
        if clone.run("git", "merge-base", "--is-ancestor", looked_at, main).returncode:
            raise Stop("--looked-at %s isn't a commit on main." % looked_at)
        print("Changed on both sides, looked at up to main %s:\n%s" % (looked_at, listed(both)))
        both &= clone.changed(looked_at, main)
    if both:
        raise Stop("main has changed files this pull request also changes:\n%s\n"
                   "Look at them (in an up-to-date clone: git log -p %s..%s -- FILE).\n"
                   "If the merge is still right, run this again with --looked-at %s"
                   % (listed(both), looked_at or bases[0], main, main))
    print("main has moved since the branch left it: %d file(s), none to stop for." % len(theirs))


def push(clone, url, merge, main):
    pushed = clone.run("git", "push", "--porcelain", url, merge + ":refs/heads/main")
    # The push's own result isn't enough: a lost connection can hide a push that arrived.
    read = clone.run("git", "fetch", "-q", "--no-tags", url, "+refs/heads/main:refs/merge/after")
    if read.returncode:
        raise Unknown("The push was sent, but main couldn't be read back. It may have arrived: check whether main "
                      "contains %s before running this again.\n%s\n%s"
                      % (merge, pushed.stderr.strip(), read.stderr.strip()))
    after = clone.git("rev-parse", "refs/merge/after")
    if clone.run("git", "merge-base", "--is-ancestor", merge, after).returncode:
        said = (pushed.stdout + pushed.stderr).strip()
        # Only git's own "rejected" is certain. After a lost connection, or a read that lags, main may still change.
        if not re.search(r"^!\t.*\t\[(remote )?rejected\]", pushed.stdout, re.M):
            raise Unknown("The push was sent, but main is %s and doesn't contain %s (yet). Check main again before "
                          "running this again.\n%s" % (after, merge, said))
        why = "main moved to %s in between. Run this again." % after if after != main else "main is still %s." % main
        raise Stop("The push was refused; %s\n%s" % (why, said))
    if after != merge:
        print("main has already moved on to %s, which contains this merge." % after)


def merge_pr(args):
    url = "git@github.com:%s.git" % args.repo
    with tempfile.TemporaryDirectory(prefix="merge-pr-") as folder:
        clone = Clone(folder, args.name, args.email)
        pull = pull_request(clone, args.repo, args.number)
        clone.git("init", "-q")
        clone.git("fetch", "-q", "--no-tags", url, "refs/heads/main:refs/merge/main",
                  "refs/pull/%d/head:refs/merge/head" % args.number)
        main, head = clone.git("rev-parse", "refs/merge/main", "refs/merge/head").split()
        print("%s #%d: %s\nmain     %s\nreviewed %s" % (args.repo, args.number, pull["title"], main, args.commit))
        if head != args.commit:
            raise Stop("The pull request's head is %s, not the reviewed commit." % head)
        check_overlap(clone, main, head, args.looked_at)

        clone.git("checkout", "-q", "--detach", main)
        message = ["Merge pull request #%d from %s/%s" % (args.number, (pull["headRepositoryOwner"] or {}).get("login")
                                                         or "unknown", pull["headRefName"]), pull["title"]]
        if args.trailer:
            message.append("\n".join(args.trailer))
        done = clone.run("git", "merge", "-q", "--no-ff", *[part for text in message for part in ("-m", text)], head)
        if done.returncode:
            conflicts = clone.git("diff", "--name-only", "--diff-filter=U", "-z").split("\0")
            raise Stop("The merge failed:\n%s" % (listed(filter(None, conflicts))
                                                  or (done.stderr or done.stdout).strip()))
        merge = clone.git("rev-parse", "HEAD")
        if clone.git("show", "-s", "--format=%P", merge) != "%s %s" % (main, head):
            raise Stop("The merge commit doesn't have main and the reviewed commit as its parents.")
        tree = clone.git("rev-parse", merge + "^{tree}")
        print("tree     %s\nFiles this changes on main:\n%s\n" % (tree, listed(clone.changed(main, merge))))
        print(clone.git("show", "-s", "--format=Author: %an <%ae>%nCommitter: %cn <%ce>%n%n%B", merge) + "\n")
        if not args.push:
            print("PREPARED only, nothing pushed. Add --push to merge.")
            return
        push(clone, url, merge, main)
        print("MERGED #%d as %s, tree %s" % (args.number, merge, tree))


def full_commit(text):
    if not re.fullmatch(r"[0-9a-f]{40}", text):
        raise argparse.ArgumentTypeError("give the full 40-character commit")
    return text


def repository(text):
    if not re.fullmatch(r"[\w.-]+/[\w.-]+", text):
        raise argparse.ArgumentTypeError("give OWNER/REPO")
    return text


def noreply(text):
    if not re.fullmatch(r"[\w.+-]+" + re.escape(NOREPLY), text):
        raise argparse.ArgumentTypeError("give a GitHub noreply address (...%s); commits are public" % NOREPLY)
    return text


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("repo", type=repository, metavar="OWNER/REPO")
    parser.add_argument("number", type=int, metavar="PR")
    parser.add_argument("commit", type=full_commit, metavar="COMMIT")
    parser.add_argument("--name", required=True, help="who is merging, for the merge commit")
    parser.add_argument("--email", required=True, type=noreply, help="the team's GitHub noreply address")
    parser.add_argument("--trailer", action="append", metavar="LINE",
                        help='line for the end of the commit message, such as "Co-Authored-By: ..."; repeatable')
    parser.add_argument("--looked-at", type=full_commit, metavar="MAIN",
                        help="you've looked at the files changed on both sides, up to this commit of main; "
                             "a later change to one of them stops again")
    parser.add_argument("--push", action="store_true", help="merge for real")
    args = parser.parse_args(argv)
    try:
        merge_pr(args)
    except Stop as stop:
        print("STOPPED, nothing merged. %s" % stop, file=sys.stderr)
        return 1
    except Unknown as unknown:
        print("UNKNOWN. %s" % unknown, file=sys.stderr)
        return 3
    return 0


if __name__ == "__main__":
    sys.exit(main())
