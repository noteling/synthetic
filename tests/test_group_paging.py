import json
import os
import subprocess
import sys
import unittest
from uuid import uuid4

from synthetics import engine, group_gate as gate, group_turns as turns, mcp
from synthetics.brain import BrainResult
from synthetics.store import Store, SESSION_ENV
from tests.test_group_gate import GateFixture


class Paging(GateFixture, unittest.TestCase):
    def test_bound_mcp(self):
        home = self.root / "1"
        epoch = self.enable()
        with self.open(epoch) as (ledger, _):
            room = ledger.create(self.request)
            for i in range(12):
                ledger.send(room, dict(text="older-canary" if i == 1 else str(i),
                                       mentions=self.members[:1], request_id=str(uuid4())))
        for _ in range(12):
            gate.dispatch(self.root, self.pin)
        turns.schedule(self.root, self.pin)
        seen = []

        def call(run, before=5, **extra):
            request = dict(jsonrpc="2.0", id=1, method="tools/call",
                           params=dict(name="desk_group_history", arguments=dict(before=before, **extra)))
            raw = subprocess.check_output(
                [sys.executable, "-m", "synthetics.mcp", "--home", str(home), "--run-id", run],
                input=json.dumps(request) + "\n", text=True, env={**os.environ, SESSION_ENV: run},
                timeout=15)
            return json.loads(raw)["result"]

        class Brain:
            def run(_, context):
                run = context["run"]["id"]
                self.assertNotIn("older-canary", str(context))
                with Store(home) as store:
                    names = lambda r: [t["name"] for t in mcp.Server(store, r).tools()]
                    self.assertNotIn("desk_group_history", names(None))
                    self.assertIn("desk_group_history", names(run))
                result = call(run, context["desk_group"]["older"])
                self.assertIn("older-canary", str(result))
                self.assertTrue(call(run, room=room)["isError"])
                self.assertTrue(call(run, 14)["isError"])
                gate.disable(self.root)
                self.assertTrue(call(run)["isError"])
                seen.append(run)
                return BrainResult('{"reply":null}')

        engine.Engine(home, Brain()).run()
        run, = seen
        self.assertTrue(call(run)["isError"])
        self.assertFalse(list((home / "runs").glob(".group-*")))
        self.assertNotIn("older-canary", (home / "runs" / (run + ".mcp.jsonl")).read_text())
