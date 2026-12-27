import io
import json
import re
import unittest
from pathlib import Path
from contextlib import redirect_stdout
from unittest.mock import Mock, patch
from synthetics import deskhand_trial as t


CHILD = "d78dd2e2242e0f62205eea3c0103520f209843eb78a740384903ea32ccc491b7"
PREVIOUS_CHILD = "ded20f451c9f2c3febdb29dc1adf8e12cb16462abe59011c72404e9270c25706"


def trace(count=200):
    rows = []
    time, budget = 0, 3500000000
    for i, site in enumerate([0, 1]+[2]*count+[3, 4]+[5, 6]*5+[7]):
        ns = 10000000 if site == 2 else 2000000
        end = time + (8888889 if count >= 225 and site == 2 else ns)
        budget -= end - time
        rows.append([i, site, ns, time, time, end, end, 3, "ok", budget, 0, -1,
                     1, 1, 1, 1, 1, 1, end-time, 4, 5, end-time, 0])
        time = end
    return ["ok", rows]


class Native(unittest.TestCase):
    def exercise(self, ok=False, capability="passive18", samples=None, **changes):
        pre = dict(exit=0, accessibility=True, screen_recording=True, post_event=True,
                   fixture_value=True, value_receipt=True, agenda=True, schema=capability, viewer=True)
        result = dict(exit=0, launched=True, slot=True, setter="verified", result=True, closed=True,
                      stage="complete", schema="passive18", pumps=trace(), child="exit:0", text="secret")
        result.update(changes)
        if capability is None:
            del pre["schema"]
        if result["schema"] is None:
            del result["schema"]
        launch = Mock(side_effect=[pre, result])
        buf = io.StringIO()
        with patch.object(t, "CHILD_SHA", "b"*64, create=True), \
                patch.object(t, "child_signed", return_value=True, create=True), \
                patch.object(t.d, "_launch", return_value=launch), patch.object(t.d, "Launcher", return_value=launch), patch.object(t.d, "_lock"), \
                patch.object(t.d, "helper_check", return_value=None), patch.object(t, "signed", return_value=True), \
                patch.object(t.d, "_idle", return_value=600), redirect_stdout(buf), \
                patch.object(t, "sample", return_value=(600, 0, 0), side_effect=samples):
            self.assertIs(getattr(t, "agenda", lambda cfg: None)(dict(helper=t.APP, job="fake-job")), ok)
        self.assertNotIn("secret", buf.getvalue())
        self.assertEqual([c.args[0] for c in launch.call_args_list],
                         [["--preflight", "--passive18"]] + ([["--passive18", "b"*64, "fake-job"]] if capability == "passive18" else []))
        return json.loads(buf.getvalue().splitlines()[-1])

    def test_open_classes(self):
        for reason in ("initialActive", "initialMissing", "initialDifferent",
                       "recheckActive", "recheckMissing", "recheckDifferent",
                       "windowActive", "windowMissing", "windowDifferent", "tabsEmpty", "documentError", "minimized", "foreground", "signature"):
            row = self.exercise(exit=6, stage="open", failure=reason)
            self.assertEqual(row.get("failure"), reason)
        for bad in ("front", "service", "initialInactive", "recheckInactive", "windowInactive", "focus", "secret", ["secret"], None, 1):
            self.assertNotIn("failure", self.exercise(exit=6, stage="open", failure=bad))
        self.assertNotIn("failure", self.exercise(exit=6, stage="field", failure="initialActive"))
        self.assertNotIn("failure", self.exercise(True, failure="initialActive"))

    def test_detail(self):
        good = ("window:AXStandardWindow", "window:AXDialog", "window:unsupported", "node:AXTabButton", "node:error-25204",
                "query:other", "windows:error-25204", "windowOwner:other", "identifier:noValue", "minimized:unsupported", "children:noValue", "press:error-25205", "closeControl", "fieldFocused", "confirm")
        for detail in good:
            for stage in ("open", "document", "close"):
                self.assertEqual(self.exercise(exit=6, stage=stage, detail=detail).get("detail"), detail)
        row = self.exercise(exit=6, stage="open", failure="subrole", detail="window:AXDialog")
        self.assertEqual((row["failure"], row.get("detail")), ("subrole", "window:AXDialog"))
        self.assertEqual(self.exercise(exit=6, stage="document", detail="check:documentEmpty").get("detail"), "check:documentEmpty")
        self.assertNotIn("detail", self.exercise(exit=6, stage="open", detail="check:documentEmpty"))
        for bad in ("secret", "window:secret", "window:AX secret", "window:AXSecret", "window:AXDialogs", "identifier:AXDialog", "minimized:success", "children:success", "node:AXTab\n",
                    "check:secret", "check:", "closeControl ", "press:", ["layout"], None, 1, True):
            self.assertNotIn("detail", self.exercise(exit=6, stage="document", detail=bad))
        self.assertNotIn("detail", self.exercise(True, detail="layout"))

    def test_child_fate(self):
        for fate in ("none", "running", "unknown", "exit:0", "exit:24", "exit:255", "signal:9"):
            for stage in ("open", "write"):
                self.assertEqual(self.exercise(exit=6, stage=stage, child=fate).get("child"), fate)
        for bad in ("exit:", "exit:024", "exit:1000", "exit:24 ", "exit:24\n", "signal:x", "secret", ["exit:0"], None, 24, True):
            self.assertNotIn("child", self.exercise(exit=6, stage="open", child=bad))
        # A complete receipt without a clean reaped child is not a pass.
        for bad in ("none", "running", "unknown", "exit:11", "exit:24", "signal:9", None):
            self.exercise(child=bad)

    def test_child_death_trace(self):
        for count in (1, 2, 7):
            rows = trace()[1][:2+count]
            row = self.exercise(exit=6, stage="open", failure="dead", child="exit:24", pumps=["dead", rows])
            self.assertEqual((row.get("pumps"), row["failure"], row["child"]), (["dead", rows], "dead", "exit:24"))
        for n in (0, 1, 2, 203, 204):
            self.assertIsNone(t._pumps(["dead", trace()[1][:n]], False))
        self.exercise(pumps=["dead", trace()[1]])

    def test_last_guard_is_terminal(self):
        rows = trace()[1][:3]
        rows[-1][8] = "idle"
        self.assertIsNotNone(t._pumps(["idle", rows], False))
        for terminal in ("ok", "Clock", "Count", "window"):
            self.assertIsNone(t._pumps([terminal, rows], False), terminal)

    def test_viewer_exit_codes(self):
        root = Path(__file__).parents[1]
        source = (root / "helpers/deskhand4/AgendaViewer.swift").read_text()
        sites = re.findall(r"\b_?exit\(([^)]*)\)", source)
        self.assertGreater(len(sites), 20)
        self.assertEqual(len(sites), len(set(sites)), "exit status reused")
        codes = sorted(map(int, sites))
        self.assertTrue(all(9 < c < 126 for c in codes), codes)
        listed = re.findall(r"^\| (\d+) \|", (root / "docs/deskhand4.md").read_text(), re.M)
        self.assertEqual(sorted(map(int, listed)), codes)

    def test_turn_reasons(self):
        for site in ("preReserve", "preSpawn", "settle", "firstWindow", "confirmWindow"):
            for cause in ("Nested Stopped Count Budget NonMain Finished CFStopped Handled Unknown "
                          "PreQuiet Pump PostQuiet Combined Cumulative").split():
                reason = site + cause
                self.assertEqual(self.exercise(exit=6, stage="open", failure=reason).get("failure"), reason)
                self.assertNotIn("failure", self.exercise(exit=6, stage="field", failure=reason))
        for reason in ("settle", "reapBudget", "refreshCount", "settlecount", "settleCount ", "settleCountXYZ"):
            self.assertNotIn("failure", self.exercise(exit=6, stage="open", failure=reason))

    def test_stale_schema(self):
        for schema in (None, True, "viewer", "passive18 "):
            with self.subTest(schema=schema):
                self.exercise(capability=schema)
                for code in (0, 6):
                    row = self.exercise(schema=schema, exit=code)
                    self.assertEqual(row["setter"], "unknown")
                    self.assertNotIn("pumps", row)
        self.assertEqual(self.exercise(True).get("schema"), "passive18")

    def test_exact(self):
        self.exercise(True)
        self.exercise(capability=False)
        for k in ("launched", "slot", "result", "closed", "setter", "stage", "exit"):
            self.exercise(**{k: "secret"})
        self.exercise(result=1)
        self.exercise(samples=[(600,0,0)]*3+[(600,0,1)])

    def test_idle_flags(self):
        # Only non-coalesced (0x100) is ignored; every other bit refuses, alone or with it.
        def idle(hid, combined, age=600, hardware=600):
            with patch.object(t.d, "_idle", return_value=hardware), \
                    patch.object(t, "sample", return_value=(age, hid, combined)):
                return t.agenda_idle()
        for hid, combined in ((0, 0), (0x100, 0), (0, 0x100), (0x100, 0x100)):
            self.assertIs(idle(hid, combined), True, (hid, combined))
            self.assertIs(idle(hid, combined, age=599), False)
            self.assertIs(idle(hid, combined, hardware=599), False)
        for bit in range(64):
            if bit != 8:
                for word in (1 << bit, 1 << bit | 0x100):
                    for pair in ((word, 0), (0, word), (word, 0x100), (0x100, word)):
                        self.assertIs(idle(*pair), False, pair)

    def test_partial(self):
        row = self.exercise(exit=6, stage="results", result=False, closed=False)
        self.assertEqual(row["setter"], "verified")
        self.assertFalse(row["result"])
        self.assertEqual(self.exercise(exit=-1)["setter"], "unknown")

    def test_child_guard(self):
        for answers in ([False], [True, False]):
            with patch.object(t, "child_signed", create=True, side_effect=answers), \
                    patch.object(t, "signed", return_value=True), patch.object(t.d, "_lock"), \
                    patch.object(t.d, "helper_check", return_value=None), patch.object(t, "agenda_idle", return_value=True), \
                    patch.object(t.d, "_launch"), patch.object(t.d, "Launcher") as launch, redirect_stdout(io.StringIO()):
                launch.return_value.return_value = dict(exit=0, accessibility=True, post_event=True,
                    screen_recording=True, fixture_value=True, value_receipt=True, schema="passive18", viewer=True, agenda=True)
                self.assertFalse(t.agenda(dict(helper=t.APP)))
                self.assertEqual(launch.call_count, len(answers)-1)

    def test_child_signature(self):
        import hashlib
        from pathlib import Path
        check = getattr(t, "child_signed", lambda: False)
        with patch.object(t.os.path, "realpath", side_effect=lambda p: p), \
                patch.object(t, "CHILD_SHA", hashlib.sha256(b"ok").hexdigest(), create=True), \
                patch.object(Path, "read_bytes", return_value=b"ok") as read, patch.object(t.subprocess, "run") as run:
            self.assertTrue(check())
            args = run.call_args.args[0]
            self.assertEqual(args[-1], t.APP+"/Contents/Helpers/AgendaViewer.app")
            self.assertIn("local.synthetics.deskhand4.viewer", args[-2])
            self.assertIn("99DTFK53X4", args[-2])
            self.assertEqual(args[1:4], ["--verify", "--strict", "-R"])
            self.assertTrue(run.call_args.kwargs["check"])
            read.return_value = b"changed"
            self.assertFalse(check())
            read.return_value = b"ok"
            with patch.object(t.os.path, "realpath", return_value="other"):
                self.assertFalse(check())

    def test_release10_disabled(self):
        from pathlib import Path
        with patch.object(t.os.path, "realpath", side_effect=lambda p: p), patch.object(Path, "read_bytes"), \
                patch.object(t.hashlib, "sha256") as digest, patch.object(t.subprocess, "run") as run:
            digest.return_value.hexdigest.return_value = "6fa3e44889e77047190de4afe12d3d5fb5d9ef44af75a0c5275e906392653442"
            self.assertFalse(t.child_signed())
            run.assert_not_called()
            digest.return_value.hexdigest.return_value = PREVIOUS_CHILD
            self.assertFalse(t.child_signed())
            run.assert_not_called()
            digest.return_value.hexdigest.return_value = CHILD
            self.assertFalse(t.child_signed())
            run.assert_not_called()

    def test_only_placed_parent(self):
        from pathlib import Path
        with patch.object(t, "CHILD_SHA", ""), patch.object(Path, "read_bytes") as read:
            self.assertFalse(t.child_signed())
            read.assert_not_called()
        def fake(argv, **opts):
            Path(argv[7]).write_text(json.dumps(dict(exit=0, accessibility=True, screen_recording=True,
                post_event=True, fixture_value=True, value_receipt=True, schema="passive18", viewer=True)))
        with patch.object(t, "CHILD_SHA", CHILD), patch.object(t, "child_signed", return_value=True), patch.object(t, "signed", return_value=True), \
                patch.object(t.d, "_lock"), patch.object(t.d, "helper_check", return_value=None), \
                patch.object(t, "agenda_idle", return_value=True), patch.object(t.d.Launcher, "instances", return_value=set()), \
                patch.object(t.subprocess, "run", side_effect=fake) as run, redirect_stdout(io.StringIO()):
            self.assertFalse(t.agenda(dict(helper="Deskhand.app")))
            run.assert_not_called()
            self.assertFalse(t.agenda(dict(helper=t.APP, job="fake-job")))
            self.assertEqual(run.call_count, 2)
            for call, args in zip(run.call_args_list, [["--preflight", "--passive18"], ["--passive18", CHILD, "fake-job"]]):
                a = call.args[0]
                self.assertEqual(a, ["/usr/bin/open", "-n", "-g", "-W", "-a", t.APP,
                                     "-o", a[7], "--stderr", a[9], "--args"] + args)

    def test_multiple_settle(self):
        for count in (2, 1000000):
            pumps = trace(225)
            for row in pumps[1][2:227]:
                row[12] = row[17] = count
                row[19:22] = [6, 1, 0]
            wire = json.dumps(dict(exit=0, pumps=pumps))
            self.assertEqual(self.exercise(True, **t.d.parse(wire)).get("pumps"), pumps)
            prefix = ["idle", pumps[1][:3]]
            self.assertEqual(t._pumps(prefix, False), prefix)

    def test_pass_scope(self):
        for lane in range(8):
            pumps = trace()
            row = next(r for r in pumps[1] if r[1] == lane)
            for a, b in [(1, 1), (2, 2), (0, 0), (2, 1), (1, 2), (1000001, 1000001)]:
                row[12], row[17] = a, b
                for edge in [(6, 1), (6, 3), (3, 1), (0, 2), (2, 7), (4, 3), (2, 5),
                             (0, 1), (6, 7), (2, 3), (4, 5)]:
                    row[19:22] = [*edge, row[18] if edge == (4, 5) else 0]
                    valid = (a == b == 1 or lane == 2 and a == b == 2) and (
                        edge in [(0, 1), (6, 7), (2, 3), (4, 5)] or a == 2 and edge == (6, 1))
                    with self.subTest(lane=lane, counts=(a, b), edge=edge):
                        self.assertEqual(bool(t._pumps(pumps, True)), valid)

    def test_multi_faults(self):
        pumps = trace()
        row = pumps[1][2]
        row[12] = row[17] = 2
        for col, value in [(22, 1), (15, 2), (10, 2), (8, "Pump"), (12, "secret")]:
            old, row[col] = row[col], value
            self.assertNotIn("pumps", self.exercise(pumps=pumps))
            row[col] = old

    def test_pump_transport(self):
        pumps = trace(225)
        wire = json.dumps(dict(exit=0, pumps=pumps))
        self.assertEqual(len(pumps[1]), 240)
        self.assertEqual(self.exercise(True, **t.d.parse(wire)).get("pumps"), pumps)
        self.assertEqual(self.exercise(exit=6, pumps=pumps).get("pumps"), pumps)

    def test_contradictory_phase_summary(self):
        for gap, left, right, wait in [
            (2000000, 4, 5, 0), (0, 4, 5, 2000000), (2000000, 6, 5, 2000000),
            (1000000, 2, 3, 1000001), (900000, 4, 5, 900001),
            (200000, 4, 5, 200000), (300000, 2, 3, 0),
            *((1000000, a, b, 500000) for a, b in [
                (0, 2), (2, 1), (6, 3), (3, 7), (4, 6), (1, 5), (2, 2)]),
        ]:
            with self.subTest(summary=(gap, left, right, wait)):
                pumps = trace()
                pumps[1][0][18:22] = [gap, left, right, wait]
                for changes in ({}, dict(exit=6, stage="write", setter="uncertain")):
                    row = self.exercise(pumps=pumps, **changes)
                    self.assertNotIn("pumps", row)
                    self.assertEqual(row["setter"], changes.get("setter", "verified"))

    def test_phase_edges(self):
        for left, right in [(0, 1), (6, 7), (2, 3), (0, 7)]:
            pumps = trace()
            first = pumps[1][0]
            first[18:22] = [1000000, left, right, 1000000]
            if right == 7 and left == 0:
                first[5] = first[18] = first[21] = 0
            self.assertEqual(self.exercise(True, pumps=pumps)["pumps"], pumps)
            first[19:21] = [2, 3] if not first[5] else [0, 7]
            self.assertNotIn("pumps", self.exercise(pumps=pumps))

    def test_bad_pumps(self):
        for bad in (None, [], ["ok", []], trace(226), ["secret", []], ["window", trace()[1]]):
            row = self.exercise(pumps=bad)
            self.assertEqual(row["setter"], "verified")
            self.assertNotIn("pumps", row)
        for i, value in enumerate([False, 1, 0, -1, 1, 0, 0, 4, "secret", 0, 1, -2,
                                   2, -1, -1, 0, 0, 0, 2000001, 8, 8, 2000001, True]):
            with self.subTest(column=i):
                pumps = trace()
                pumps[1][0][i] = value
                self.assertNotIn("pumps", self.exercise(pumps=pumps))
                row = self.exercise(exit=6, stage="write", setter="uncertain", pumps=pumps)
                self.assertEqual(row["setter"], "uncertain")
                self.assertNotIn("pumps", row)

    def test_missing_or_inconsistent_turns(self):
        for trace_rows in (trace(1), trace(201), trace(0)):
            self.assertNotIn("pumps", self.exercise(pumps=trace_rows))
        for col, bad in [(1, 4), (22, 1), (3, 0), (8, "Nested")]:
            pumps = trace()
            pumps[1][4][col] = bad
            self.assertNotIn("pumps", self.exercise(pumps=pumps))

    def test_refusal_prefix(self):
        for cf, cause in [(1, "Finished"), (2, "CFStopped"), (4, "Handled"), (0, "Unknown")]:
            rows = trace()[1][:3]
            rows[-1][6:9] = [-1, cf, cause]
            pumps = [cause, rows]
            self.assertEqual(self.exercise(exit=6, pumps=pumps, stage="open").get("pumps"), pumps)
        rows = trace()[1][:3]
        rows[-1][5:12] = [94000000, 175000000, 3, "PostQuiet", 3325000000, 6, 0]
        pumps = ["PostQuiet", rows]
        # A stale 10ms gap across seven intervals cannot span 90ms.
        bad = self.exercise(exit=6, pumps=pumps, stage="open", failure="settlePump")
        self.assertNotIn("pumps", bad)
        self.assertEqual(bad["failure"], "settlePump")
        rows[-1][18:22] = [80000000, 5, 6, 10000000]
        row = self.exercise(exit=6, pumps=pumps, stage="open", failure="settlePump")
        self.assertEqual(row.get("pumps"), pumps)
        self.assertEqual(row.get("failure"), "settlePump")
