import io
import json
import unittest
from contextlib import redirect_stdout
from unittest.mock import Mock, patch
from synthetics import deskhand_trial as t


class Native(unittest.TestCase):
    def exercise(self, ok=False, capability=True, samples=None, **changes):
        pre = dict(exit=0, accessibility=True, screen_recording=True, post_event=True,
                   fixture_value=True, value_receipt=True, agenda=capability)
        result = dict(exit=0, slot=True, setter="verified", result=True, closed=True,
                      stage="complete", text="secret")
        result.update(changes)
        launch = Mock(side_effect=[pre, result])
        buf = io.StringIO()
        with patch.object(t.d, "_launch", return_value=launch), patch.object(t.d, "_lock"), \
                patch.object(t.d, "helper_check", return_value=None), patch.object(t, "signed", return_value=True), \
                patch.object(t.d, "_idle", return_value=600), redirect_stdout(buf), \
                patch.object(t, "sample", return_value=(600, 0, 0), side_effect=samples):
            self.assertIs(getattr(t, "agenda", lambda cfg: None)({}), ok)
        self.assertNotIn("secret", buf.getvalue())
        self.assertEqual([c.args[0] for c in launch.call_args_list],
                         [["--preflight"]] + ([["--agenda"]] if capability else []))
        return json.loads(buf.getvalue().splitlines()[-1])

    def test_exact(self):
        self.exercise(True)
        self.exercise(capability=False)
        for k in ("slot", "result", "closed", "setter", "stage", "exit"):
            self.exercise(**{k: "secret"})
        self.exercise(result=1)
        self.exercise(samples=[(600,0,0)]*3+[(600,0,1)])

    def test_partial(self):
        row = self.exercise(exit=6, stage="results", result=False, closed=False)
        self.assertEqual(row["setter"], "verified")
        self.assertFalse(row["result"])
        self.assertEqual(self.exercise(exit=-1)["setter"], "unknown")
