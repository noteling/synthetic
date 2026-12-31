"""scripts/merge_pr.py against throwaway repositories on this disk; `gh` is a stand-in and GitHub is never reached."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "merge_pr.py"
EMAIL = "1+team@users.noreply.github.com"
REPO = "acme/thing"


class MergePr(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.remote, self.work, self.bin = self.root / "remote.git", self.root / "work", self.root / "bin"
        self.bin.mkdir()
        # Git itself sends the GitHub address to the folder, so the script needs no test switch.
        config = self.root / "gitconfig"
        config.write_text('[url "%s"]\n\tinsteadOf = git@github.com:%s.git\n'
                          '[user]\n\tname = Someone\n\temail = private@example.com\n' % (self.remote, REPO))
        self.env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
        self.env.update(GIT_CONFIG_GLOBAL=str(config), GIT_CONFIG_NOSYSTEM="1",
                        PATH=str(self.bin) + os.pathsep + os.environ["PATH"])
        self.pull = {"state": "OPEN", "isDraft": False, "baseRefName": "main", "headRefName": "wren/fix",
                     "headRepositoryOwner": {"login": "acme"}, "title": "Fix the thing"}
        self.sh("git", "init", "-q", "--bare", str(self.remote), cwd=self.root)
        self.sh("git", "init", "-q", str(self.work), cwd=self.root)
        self.base = self.commit(shared="".join("line %d\n" % n for n in range(20)), other="other\n", doc="doc\n")
        self.to_main(self.base)
        self.head = self.commit(shared=self.lines(0, "from the pull request"))
        self.to_pull(self.head)

    def sh(self, *command, cwd=None):
        return subprocess.run(command, cwd=str(cwd or self.work), env=self.env, check=True, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, universal_newlines=True).stdout.strip()

    def lines(self, number, text):
        return "".join("%s\n" % (text if n == number else "line %d" % n) for n in range(20))

    def commit(self, on=None, **files):
        if on:
            self.sh("git", "checkout", "-q", "--detach", on)
        for name, text in files.items():
            (self.work / name).write_text(text)
        self.sh("git", "add", "-A")
        self.sh("git", "commit", "-q", "-m", "change " + " ".join(files))
        return self.sh("git", "rev-parse", "HEAD")

    def to_main(self, commit):
        self.sh("git", "push", "-q", "-f", str(self.remote), commit + ":refs/heads/main")

    def to_pull(self, commit):
        self.sh("git", "push", "-q", "-f", str(self.remote), commit + ":refs/pull/7/head")

    def main(self):
        return self.sh("git", "rev-parse", "refs/heads/main", cwd=self.remote)

    def show(self, form):
        return self.sh("git", "show", "-s", "--format=" + form, "refs/heads/main", cwd=self.remote)

    def merge(self, *options, commit=None, env=None):
        gh = self.bin / "gh"
        gh.write_text("#!/bin/sh\ncat <<'END'\n%s\nEND\n" % json.dumps(self.pull))
        gh.chmod(0o755)
        done = subprocess.run([sys.executable, "-I", str(SCRIPT), REPO, "7", commit or self.head, "--name", "Wren",
                               "--email", EMAIL, *options], cwd=str(self.root), env=dict(self.env, **(env or {})),
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True)
        return done.returncode, done.stdout

    def stops(self, text, *options, **named):
        before = self.main()
        code, out = self.merge("--push", *options, **named)
        self.assertEqual(code, 1, out)
        self.assertIn("STOPPED, nothing merged", out)
        self.assertIn(text, out)
        self.assertEqual(self.main(), before)
        return out

    def test_only_prepares_unless_told_to_push(self):
        code, out = self.merge()
        self.assertEqual(code, 0, out)
        self.assertIn("PREPARED only", out)
        self.assertIn("Files this changes on main:\n  shared\n", out)
        self.assertEqual(self.main(), self.base)

    def test_pushes_a_merge_commit_with_the_given_identity(self):
        # The identity in the caller's shell and git configuration must not get into a public commit.
        code, out = self.merge("--push", "--trailer", "Co-Authored-By: A <a@example.com>",
                               env={"GIT_AUTHOR_NAME": "Shell", "GIT_AUTHOR_EMAIL": "private@example.com",
                                    "GIT_COMMITTER_EMAIL": "private@example.com"})
        self.assertEqual(code, 0, out)
        self.assertIn("MERGED #7 as %s" % self.main(), out)
        self.assertEqual(self.show("%P"), "%s %s" % (self.base, self.head))
        self.assertEqual(self.show("%an <%ae> %cn <%ce>"), "Wren <{0}> Wren <{0}>".format(EMAIL))
        self.assertEqual(self.show("%B").strip(), "Merge pull request #7 from acme/wren/fix\n\nFix the thing\n\n"
                                                  "Co-Authored-By: A <a@example.com>")

    def test_a_callers_git_dir_is_left_alone(self):
        before = self.sh("git", "for-each-ref") + self.sh("git", "rev-parse", "HEAD")
        code, out = self.merge("--push", env={"GIT_DIR": str(self.work / ".git"), "GIT_WORK_TREE": str(self.work)})
        self.assertEqual(code, 0, out)
        self.assertEqual(self.sh("git", "for-each-ref") + self.sh("git", "rev-parse", "HEAD"), before)

    def test_works_from_a_folder_with_a_broken_git_file(self):
        (self.root / ".git").write_text("gitdir: /nonexistent/nowhere\n")
        code, out = self.merge("--push")
        self.assertEqual(code, 0, out)

    def test_stops_when_the_head_is_not_the_reviewed_commit(self):
        self.to_pull(self.commit(doc="pushed after the review\n"))
        self.stops("not the reviewed commit")

    def test_stops_on_a_pull_request_that_is_not_open_for_main(self):
        for change, text in (({"state": "CLOSED"}, "is closed"), ({"isDraft": True}, "is a draft"),
                             ({"baseRefName": "wren/first"}, "meant for wren/first")):
            with self.subTest(text):
                kept, self.pull = self.pull, dict(self.pull, **change)
                self.stops(text)
                self.pull = kept

    def test_stops_when_main_already_has_it(self):
        self.to_main(self.head)
        self.stops("already contains")

    def test_carries_on_when_main_moved_elsewhere(self):
        moved = self.commit(on=self.base, other="new\n")
        self.to_main(moved)
        code, out = self.merge("--push")
        self.assertEqual(code, 0, out)
        self.assertIn("main has moved since the branch left it: 1 file(s)", out)
        self.assertEqual(self.show("%P"), "%s %s" % (moved, self.head))

    def test_stops_on_a_file_changed_on_both_sides_until_looked_at(self):
        first = self.commit(on=self.base, shared=self.lines(19, "from main"), other="new\n")
        self.to_main(first)
        out = self.stops("--looked-at " + first)
        self.assertIn("also changes:\n  shared\n", out)
        self.assertNotIn("  other\n", out)

        # Looking covers main only up to that commit: a later change to the same file stops again,
        second = self.commit(on=first, shared=self.lines(19, "from main again"))
        self.to_main(second)
        self.stops("--looked-at " + second, "--looked-at", first)
        # and a later change elsewhere doesn't.
        self.to_main(self.commit(on=second, doc="new\n"))
        code, out = self.merge("--push", "--looked-at", second)
        self.assertEqual(code, 0, out)
        merged = self.sh("git", "show", "refs/heads/main:shared", cwd=self.remote)
        self.assertIn("from the pull request", merged)
        self.assertIn("from main again", merged)

    def test_a_file_main_moved_away_counts_as_changed(self):
        self.sh("git", "checkout", "-q", "--detach", self.base)
        self.sh("git", "mv", "shared", "elsewhere")
        self.to_main(self.commit())
        self.stops("also changes:\n  shared\n")

    def test_looked_at_must_be_on_main(self):
        self.to_main(self.commit(on=self.base, shared=self.lines(19, "from main")))
        self.stops("isn't a commit on main", "--looked-at", self.head)

    def test_stops_on_a_conflict_even_when_looked_at(self):
        main = self.commit(on=self.base, shared=self.lines(0, "from main"))
        self.to_main(main)
        self.stops("The merge failed:\n  shared", "--looked-at", main)

    def test_a_main_that_moves_before_the_push_is_not_overwritten(self):
        moved = self.commit(on=self.base, other="new\n")
        self.sh("git", "push", "-q", str(self.remote), moved + ":refs/heads/spare")
        # After the merge is made and before the push looks at main; later than that, git refuses even a forced push.
        self.hook("post-merge", 'git --git-dir="%s" update-ref refs/heads/main %s' % (self.remote, moved))
        code, out = self.merge("--push")
        self.assertEqual(code, 1, out)
        self.assertIn("The push was refused; main moved to %s" % moved, out)
        self.assertEqual(self.main(), moved)

    def test_a_refused_push_says_main_is_unchanged(self):
        self.server_hook("pre-receive", "exit 1")
        self.stops("The push was refused; main is still " + self.base)

    def test_says_unknown_when_an_accepted_push_does_not_show(self):
        self.server_hook("post-receive", "git update-ref refs/heads/main " + self.base)
        self.unknown("main is %s and doesn't contain" % self.base)

    def test_says_unknown_when_the_push_fails_without_a_rejection(self):
        # As after a lost connection: git reports a failure, but not that the other side said no.
        self.hook("pre-push", "exit 1")
        self.unknown("main is %s and doesn't contain" % self.base)

    def test_says_unknown_when_main_cannot_be_read_back(self):
        self.server_hook("post-receive", 'mv "%s" "%s"' % (self.remote, self.root / "gone.git"))
        self.unknown("couldn't be read back")

    def server_hook(self, name, line):
        hook = self.remote / "hooks" / name
        hook.write_text("#!/bin/sh\n%s\n" % line)
        hook.chmod(0o755)

    def unknown(self, text):
        code, out = self.merge("--push")
        self.assertEqual(code, 3, out)
        self.assertIn("UNKNOWN", out)
        self.assertIn(text, out)
        self.assertNotIn("nothing merged", out)

    def hook(self, name, line):
        hooks = self.root / "hooks"
        hooks.mkdir()
        (hooks / name).write_text("#!/bin/sh\nunset GIT_DIR\n%s\n" % line)
        (hooks / name).chmod(0o755)
        self.sh("git", "config", "--global", "core.hooksPath", str(hooks))

    def test_refuses_a_short_commit_and_a_private_address(self):
        for options, text in ((dict(commit=self.head[:12]), "full 40-character commit"),
                              (dict(), "noreply address")):
            extra = () if options else ("--email", "me@example.com")
            code, out = self.merge(*extra, **options)
            self.assertEqual(code, 2, out)
            self.assertIn(text, out)


if __name__ == "__main__":
    unittest.main()
