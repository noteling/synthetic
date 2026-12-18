"""Native owner inbox isolation. All homes and channel registrations are disposable."""
import json
import subprocess
import sys
import time
import unittest
from pathlib import Path
from unittest.mock import Mock

from synthetics import answer_desk, capture, desk_feed, sharedstatus
from synthetics.capture import write_humans
from synthetics.store import Store
from tests import test_i25_answer_desk as fixture


class ListReads(fixture.DeskBase):
    def inbox(self, cookie):
        code, _, raw = self.request("GET", "/api/v1/inbox", cookie=cookie)
        self.assertEqual(code, 200, raw)
        return json.loads(raw)

    def test_exact_marks_before_summary(self):
        _, cookie = self.paired()
        ordinary = ["[suggest]No space", "[suggest]\tTab", "[suggest] [notice] Stack",
                    "[suggest]  \nMissing", "[Suggest] Case", "Quote\n[suggest] Later"]
        with Store(self.home) as store:
            ids = [store.question_ask("david", body, key=str(i))["id"] for i, body in enumerate(ordinary)]
            store.question_ask("david", "[suggest] " + " " * 70 + "Publish?\nPRIVATE", key="opt")
            store.message_send("david", "[suggest] PRIVATE", key="dm")
            sharedstatus.write(store)
        data = self.inbox(cookie)
        self.assertNotIn("PRIVATE", json.dumps(data))
        self.assertEqual([r["title"] for r in data["you_could"]], ["Publish?"])
        self.assertEqual([r["ref"]["id"] for r in data["needs_you"]], [self.question["id"]] + ids)

    def test_stale_question_and_link(self):
        _, cookie = self.paired()
        with Store(self.home) as store:
            q = store.question_ask("david", "[suggest] Stale?", key="opt")
            sharedstatus.write(store)
            store.question_close(q["id"], "withdrawn")
            store.question_close(self.question["id"], "withdrawn")
        data = self.inbox(cookie)
        self.assertFalse(data["you_could"])
        self.assertFalse(data["needs_you"])
        self.assertFalse([r for r in data["blockers"] if r["on_whom"]])

    def test_changed_home_cannot_retarget_cookie(self):
        _, cookie = self.paired()
        write_humans(self.home, {"default_human": "alex", "senders": ["alex"],
                                 "channel_prefixes": ["lookout:"]})
        with Store(self.home) as store:
            q = store.question_ask("alex", "[suggest] PRIVATE", key="opt")
            sharedstatus.write(store)
        for path in ("/api/v1/inbox", "/", "/api/v1/q/rowan/" + q["id"], "/q/rowan/" + q["id"]):
            with self.subTest(path=path):
                code, _, raw = self.request("GET", path, cookie=cookie)
                self.assertNotIn("PRIVATE", raw)
                if "/q/" in path:
                    self.assertIn(code, (401, 404))

    def test_export_cannot_invent_suggestion_or_dependency(self):
        _, cookie = self.paired()
        status = sharedstatus.read(self.home)
        status["docket"]["items"][0]["summary"] = "[suggest] PRIVATE"
        status["questions_open"][0]["to"] = "PRIVATE"
        sharedstatus.path(self.home).write_text(json.dumps(status))
        data = self.inbox(cookie)
        self.assertNotIn("PRIVATE", json.dumps(data))
        self.assertFalse(data["you_could"])


class MalformedRows(unittest.TestCase):
    def test_missing_timestamp_does_not_hide_next_question(self):
        scope = Mock()
        scope.question.side_effect = [dict(body="broken"), dict(body="ok", created_at="2026-12-01T00:00:00Z")]
        status = dict(docket=dict(items=[dict(question_id="a"), dict(question_id="b")]))
        rows = desk_feed._questions(scope, Path("rowan"), status)
        self.assertEqual([row["ref"]["id"] for _, row in rows], ["b"])

    def test_journal_without_valid_home_is_not_owned(self):
        scope = answer_desk.Scope(None, None, "david")
        for entry in (dict(sender="david"), dict(sender="david", home=["rowan"])):
            with self.subTest(entry=entry):
                self.assertFalse(scope.owns(entry))


class FeedOrder(unittest.TestCase):
    def test_conflicts_removed_before_limit_and_utc_ties(self):
        def rows(root):
            for n in range(50):
                key = f"late-{n:02}"
                yield "worth_noticing", dict(id=key, title=key, timestamp=None,
                                             employee="Alex", home="a", ref=dict(kind="notice", id=key))
            for i, key in enumerate(("bad", "bad", "z", "a", "b")):
                at = "2026-12-18T21:00:00Z" if key != "a" else "2026-12-18T21:00:00.000000Z"
                yield "worth_noticing", dict(id=key, title=str(i), timestamp=at,
                                             employee="Alex", home="a", ref=dict(kind="notice", id=key))
        expected = ["a", "b", "z"] + [f"late-{n:02}" for n in range(47)]
        self.assertEqual([r["id"] for r in desk_feed.inbox(None, (rows,))["worth_noticing"]], expected)


class OwnerScope(fixture.DeskBase):
    def other_home(self):
        other = self.root / "second"
        with Store(other) as store:
            store.initialize("PRIVATE", "maintainer")
            write_humans(other, {"default_human": "alex", "senders": ["alex"],
                                 "channel_prefixes": ["lookout:"]})
            work = store.work_put(title="PRIVATE", key="a")
            qid = store.question_ask("alex", "PRIVATE", work_id=work["id"], key="q")["id"]
            sharedstatus.write(store)
        out = subprocess.run([sys.executable, "-m", "synthetics", "--home", str(other), "channel", "register",
                              "lookout-desk", "--source-prefix", "lookout:", "--key-file", str(self.key)],
                             capture_output=True, text=True, timeout=60)
        self.assertEqual(out.returncode, 0, out.stderr)
        answer_desk.journal_claim(self.root, "second", qid, "a"*32, "context", "alex", None)
        return qid

    def test_owner_matrix(self):
        _, cookie = self.paired()
        qid = self.other_home()
        for prefix, index in (("", "/"), ("/api/v1", "/api/v1/inbox")):
            with self.subTest(index=index):
                code, _, raw = self.request("GET", index, cookie=cookie)
                self.assertEqual(code, 200)
                self.assertIn(self.question["id"], raw)
                self.assertNotIn(qid, raw)
                self.assertNotIn("PRIVATE", raw)
            with self.subTest(detail=prefix):
                code, _, raw = self.request("GET", prefix + "/q/second/" + qid, cookie=cookie)
                self.assertEqual(code, 404)
                self.assertNotIn("PRIVATE", raw)

    def test_foreign_post_with_valid_token(self):
        # Even a paired native client with the cookie can compute a valid token.
        cookie = answer_desk.redeem(self.root, answer_desk.pair(self.root))
        qid = self.other_home()
        with Store(self.root / "second") as store:
            web_id = store.question_ask("alex", "Other question", key="web")["id"]
        for native, qid in ((True, qid), (False, web_id)):
            with self.subTest(native=native):
                nonce = "d" * 32
                if native:
                    path = "/api/v1/q/second/" + qid
                    token = answer_desk.csrf(cookie, "v1/second/" + qid, nonce)
                    args = dict(raw=json.dumps(dict(answer="yes", nonce=nonce, token=token)).encode(),
                                headers={"Content-Type": "application/json"})
                else:
                    path = "/a/second/" + qid
                    args = dict(fields=dict(answer="yes", nonce=nonce, csrf=answer_desk.csrf(cookie, qid, nonce)))
                code = self.request("POST", path, cookie=cookie, **args)[0]
                with Store(self.root / "second") as store:
                    self.assertEqual(store._get("questions", qid)["status"], "open")
                self.assertEqual(code, 409)

    def test_pair_mixed(self):
        self.other_home()
        cmd = [sys.executable, "-m", "synthetics", "--home", str(self.home), "answer-desk", "pair"]
        for args in ([], ["--human", "unknown"], ["--human", "alex"]):
            with self.subTest(args=args):
                out = subprocess.run(cmd + args, capture_output=True, text=True, timeout=60)
                if args == ["--human", "alex"]:
                    self.assertEqual(out.returncode, 0, out.stderr)
                    cookie = answer_desk.redeem(self.root, out.stdout.strip().split()[-1])
                    raw = self.request("GET", "/", cookie=cookie)[2]
                    self.assertIn("PRIVATE", raw)
                    self.assertNotIn(self.question["id"], raw)
                else:
                    self.assertNotEqual(out.returncode, 0)
                    self.assertIn("no matching" if args else "--human", out.stderr.lower())

    def test_legacy(self):
        _, cookie = self.paired()
        path = self.root / "answer-desk" / "sessions.json"
        path.write_text(json.dumps({"sessions": {answer_desk._sha(cookie): time.time()+3600}}))
        for index in ("/", "/api/v1/inbox"):
            with self.subTest(index=index):
                code, _, raw = self.request("GET", index, cookie=cookie)
                self.assertEqual(code, 401)
                self.assertIn("pair again", raw)

    def test_reply_does_not_follow_reassigned_home(self):
        _, cookie = self.paired()
        _, nonce, token = self.form(cookie)
        _, headers, _ = self.request("POST", "/a/rowan/" + self.question["id"],
                                     dict(nonce=nonce, csrf=token, answer="yes"), cookie=cookie)
        url = headers["Location"]
        with Store(self.home) as store:
            store.message_send("david", "PRIVATE", in_reply_to=url.split("/")[-1], key="reply")
        self.assertIn("PRIVATE", self.request("GET", url, cookie=cookie)[2])
        write_humans(self.home, {"default_human": "alex", "senders": ["alex"],
                                 "channel_prefixes": ["lookout:"]})
        _, new_cookie = self.paired()
        for user in (cookie, new_cookie):
            with self.subTest(old=user == cookie):
                self.assertNotIn("PRIVATE", self.request("GET", url, cookie=user)[2])

    def test_expired_inbox(self):
        code = answer_desk.pair(self.root, now=1)
        cookie = answer_desk.redeem(self.root, code, now=2)
        self.assertEqual(self.request("GET", "/api/v1/inbox", cookie=cookie)[0], 401)
        self.assertEqual(self.request("GET", "/", cookie=cookie)[0], 303)
        self.assertNotIn(self.question["id"], "".join(self.pages))


class Projects(fixture.DeskBase):
    inbox = ListReads.inbox

    def test_grants_and_originals(self):
        _, cookie = self.paired()
        author = sharedstatus.read(self.home)["employee"]
        with Store(self.home) as store, capture.open_project(store, "reports") as project:
            project.grant(author, "post", by="operator")
            project.append([dict(kind="post", body=dict(topic="[notice] Report", body="PRIVATE"))],
                           author=author)
            for mode in ("post", "read", "write", None):
                if mode:
                    project.grant(author, mode, by="operator")
                else:
                    project.revoke(author, by="operator")
                with self.subTest(mode=mode):
                    titles = [r["title"] for r in self.inbox(cookie)["worth_noticing"]]
                    self.assertEqual(titles, ["Report"] if mode in ("post", "write") else [])

    def test_unauthorized_before_limit(self):
        _, cookie = self.paired()
        author = sharedstatus.read(self.home)["employee"]
        with Store(self.home) as store, capture.open_project(store, "reports") as project:
            project.grant(author, "post", by="operator")
            project.grant("elsewhere", "write", by="operator")
            topics = ["[notice]   Visible", "[notice]No", "[notice] [notice] No",
                      "[notice] ", "[Notice] No", "[suggest] No"]
            project.append([dict(kind="post", body=dict(topic=t, body="PRIVATE")) for t in topics],
                           author=author)
            project.append([dict(kind="post", body=dict(topic="[notice] PRIVATE", body="no"))
                            for _ in range(50)], author="elsewhere")
            self.assertEqual([r["title"] for r in self.inbox(cookie)["worth_noticing"]], ["Visible"])

    def test_duplicate_across_owners_does_not_claim_board(self):
        _, cookie = self.paired()
        author = sharedstatus.read(self.home)["employee"]
        OwnerScope.other_home(self)
        other = self.root / "second"
        status = sharedstatus.read(other)
        status["employee"] = author
        sharedstatus.path(other).write_text(json.dumps(status))
        with Store(self.home) as store, capture.open_project(store, "reports") as project:
            project.grant(author, "post", by="operator")
            project.append([dict(kind="post", body=dict(topic="[notice] PRIVATE", body="no"))], author=author)
            self.assertFalse(self.inbox(cookie)["worth_noticing"])

    def test_owner_work_does_not_imply_project_access(self):
        _, cookie = self.paired()
        status = sharedstatus.read(self.home)
        status["works"][0]["published"] = "reports"
        sharedstatus.path(self.home).write_text(json.dumps(status))
        blocker, = self.inbox(cookie)["blockers"]
        self.assertNotIn("project", blocker["ref"])
