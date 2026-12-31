"""A failed read of the run must not give a meeting session more tools, or make a finished call look failed."""
import contextlib
import io
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from synthetics import floortools, mcp
from synthetics.store import Store


class RunReadFails(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.home = Path(folder.name)
        self.store = Store(self.home)
        self.addCleanup(self.store.close)
        self.store.initialize("Test", "engineer", "test")
        self.fails = 0
        real = self.store.run_get

        def run_get(identifier):
            if self.fails:
                self.fails -= 1
                raise sqlite3.OperationalError("database is locked")
            return real(identifier)
        patcher = patch.object(self.store, "run_get", run_get)
        patcher.start()
        self.addCleanup(patcher.stop)

    def server(self, fails=0, meeting=False, **options):
        if meeting:
            self.store.meeting_begin("m1", "stand")
            hold = self.store.meeting_attach("m1")
            self.run_id = self.store.meeting_run_begin("m1", hold["token"], text_mode="hash")["id"]
            self.addCleanup(self.store.meeting_end, "m1", token=hold["token"])
        else:
            self.run_id = self.store.run_begin()["id"]
        self.fails = fails
        return mcp.Server(self.store, self.run_id, **options)

    def queued(self):
        return [m["id"] for m in self.store.outbox_list()]

    @staticmethod
    def names(server):
        return {tool["name"] for tool in server.tools()}

    def quiet(self):
        return contextlib.redirect_stderr(io.StringIO())

    def receipts(self):
        path = self.home / "runs" / (self.run_id + ".mcp.jsonl")
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def test_a_meeting_whose_first_read_failed_lists_only_meeting_tools(self):
        self.assertEqual(self.names(self.server(fails=1, meeting=True)), set(floortools.MEETING_TOOLS))

    def test_a_meeting_whose_first_read_failed_refuses_other_tools(self):
        first = self.server(meeting=True)
        for name, args in (("outbox_list", {}), ("message_send", dict(to="x", body="y", key="k")),
                           ("desk_group_history", dict(before=None)), ("boxed_shell", dict(command="true"))):
            with self.subTest(name):
                self.fails = 1
                server = mcp.Server(self.store, first.run_id, boxed=True)  # called without a tool list first
                with self.assertRaisesRegex(ValueError, "Unknown tool"):
                    server.call(name, args)
        self.assertEqual(self.queued(), [])

    def test_a_meeting_whose_first_read_failed_gets_its_text_mode_and_voice(self):
        with patch.dict("os.environ", SYNTHETICS_SAY_GRANT="/nonexistent/grant"):
            server = self.server(fails=1, meeting=True)
            self.assertIn("say", self.names(server))
            with patch.object(floortools, "call", return_value={}) as call:
                server.call("floor_commit", dict(ask="a1", text="t"))
        self.assertEqual((call.call_args[0][1], call.call_args[1]["text_mode"]), ("m1", "hash"))

    def nothing_runs_until_read(self, meeting):
        server = self.server(fails=10, meeting=meeting)
        with self.quiet():
            self.assertEqual(self.names(server), set(floortools.MEETING_TOOLS))  # never the full list while unread
            with self.assertRaises(sqlite3.OperationalError):
                server.call("message_send", dict(to="x", body="y", key="k"))
        self.assertEqual(self.queued(), [])
        self.fails = 0
        return server

    def test_a_meeting_runs_nothing_until_its_run_is_read(self):
        server = self.nothing_runs_until_read(meeting=True)
        self.assertEqual(self.names(server), set(floortools.MEETING_TOOLS))

    def test_an_ordinary_session_runs_nothing_until_its_run_is_read(self):
        server = self.nothing_runs_until_read(meeting=False)
        self.assertIn("message_send", self.names(server))
        server.call("message_send", dict(to="x", body="y", key="k"))
        self.assertEqual(len(self.queued()), 1)

    def test_a_finished_call_stays_finished_when_the_receipt_cannot_read_the_run(self):
        server = self.server()
        real = self.store.message_send

        def then_locked(**arguments):
            value = real(**arguments)
            self.fails = 10
            return value
        with patch.object(self.store, "message_send", then_locked), self.quiet():
            sent = server.call("message_send", dict(to="x", body="y", key="k"))
        self.fails = 0
        self.assertEqual(self.queued(), [sent["id"]])
        self.assertEqual([(r["tool"], r["success"]) for r in self.receipts()], [("message_send", True)])

    def test_a_refused_call_keeps_its_own_error_when_the_receipt_cannot_read_the_run(self):
        server = self.server()
        self.fails = 10
        with self.quiet(), self.assertRaisesRegex(ValueError, "Unknown tool: nope"):
            server.call("nope", {})

    def test_a_run_the_store_does_not_know_still_leaves_no_receipt(self):
        server = mcp.Server(self.store, "run-unknown")
        server.call("outbox_list", {})
        self.assertFalse((self.home / "runs" / "run-unknown.mcp.jsonl").exists())


if __name__ == "__main__":
    unittest.main()
