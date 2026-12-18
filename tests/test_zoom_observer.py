"""Synthetic window generations and subprocess receipts only."""
import json
import subprocess
import time
import unittest
from unittest.mock import Mock, patch

from synthetics import noteling_audio, zoom_launch
from tests.test_noteling_audio import BASE, EXE, NUMBER, READ, joined, receipt


IDENTITY = dict(pid=4, pid_started=567, window_id=10)


def identified(result, **fields):
    result.stdout = json.dumps(dict(json.loads(result.stdout), **fields)).encode()
    return result


class Observation(unittest.TestCase):
    def setUp(self):
        native = patch.object(subprocess, "run")
        self.run = native.start()
        self.addCleanup(native.stop)
        self.run.side_effect = [receipt(baseline=BASE), *self.entry()]
        self.audio = noteling_audio.prepare(NUMBER, EXE, enabled=True)
        self.snapshot = Mock(return_value=[4, 567, 8, 9])
        from synthetics.zoom_observer import Observer
        self.port = Observer(self.snapshot, lambda path: path == EXE)

    def entry(self, started=567):
        fields = dict(IDENTITY, pid_started=started)
        return [receipt(pressed=False, audio_state="not_joined", **fields),
                identified(joined("muted"), **fields)]

    def bind(self, window=None):
        observe = self.port.arm(self.audio)
        self.snapshot.return_value = window if window is not None else [4, 567, 8, 10]
        with patch.object(zoom_launch, "launch_zoom", return_value="dispatched"):
            self.assertEqual(zoom_launch._enter(self.audio, NUMBER, None, lambda: True,
                                                lambda audio: True), "dispatched")
        evidence = observe(self.audio)
        self.run.side_effect = None
        self.run.reset_mock()
        return self.audio.bind_speech(evidence, self.port.run)

    def answer(self, **fields):
        return receipt(pressed=True, state_before="muted", state_after="unmuted", **fields)

    def test_matching_receipts(self):
        mic = self.bind()
        self.assertEqual(mic.budget, 4)
        self.run.return_value = self.answer(**IDENTITY)
        self.assertTrue(mic("unmute"))
        self.assertLessEqual(self.run.call_args.kwargs["timeout"], 4)
        self.assertIn("--mic-only", self.run.call_args.args[0])
        self.run.return_value = receipt(pressed=True, state_before="unmuted", state_after="muted",
                                        pid=4, pid_started=567, window_id=10)
        self.assertTrue(mic("mute"))
        self.run.return_value = self.answer()
        self.assertFalse(mic("unmute"))

    def test_prior_wrong_pid(self):
        self.snapshot.return_value = [5, 567]
        with self.assertRaises(ValueError):
            self.port.arm(self.audio)

    def test_preexisting_window(self):
        self.snapshot.return_value = [4, 567, 10]
        with self.assertRaises(ValueError):
            self.bind()

    def test_two_new_windows(self):
        with self.assertRaises(ValueError):
            self.bind([4, 567, 8, 10, 11])
        self.assertIsNone(self.port.bound)

    def test_no_press_on_changed_generation(self):
        mic = self.bind()
        self.snapshot.return_value = [4, 568, 10]
        self.assertFalse(mic("unmute"))
        self.run.assert_not_called()

    def test_lost_window_after_press(self):
        mic = self.bind()
        self.snapshot.side_effect = [[4, 567, 10], [4, 567, 11]]
        self.run.return_value = self.answer()
        self.assertFalse(mic("unmute"))
        self.run.assert_called_once()

    def test_receipt_disagreement(self):
        mic = self.bind()
        wrong = self.answer()
        wrong.returncode = 11
        self.run.return_value = wrong
        self.assertFalse(mic("unmute"))

    def test_partial_or_changed_native_identity(self):
        mic = self.bind()
        for fields in [dict(pid=4), dict(pid=4, pid_started=567, window_id=11),
                       dict(pid=4, pid_started=568, window_id=10)]:
            self.run.return_value = self.answer(**fields)
            self.assertFalse(mic("unmute"))

    def test_expired_during_observation(self):
        mic = self.bind()
        with patch.object(time, "monotonic", return_value=0) as clock:
            def slow_snapshot(timeout):
                clock.return_value = 5
                return [4, 567, 10]
            self.snapshot.side_effect = slow_snapshot
            self.assertFalse(mic._readback("unmute", 4))
        self.run.assert_not_called()

    def test_entry_generation_checked(self):
        for fields in [{}, dict(window_id=10), dict(IDENTITY, window_id=11)]:
            self.run.side_effect = [self.entry()[0], identified(joined("muted"), **fields)]
            self.snapshot.return_value = [4, 567, 8, 9]
            with self.assertRaises(ValueError):
                self.bind()
            self.assertIsNone(self.port.bound)
            self.audio.next_step = "audio"
            self.audio.entry_ids.clear()

    def test_unrelated_normal(self):
        # Legacy helper sees only unrelated layer-zero 10, not meeting 11.
        self.snapshot.return_value = [4, 567, 8]
        self.run.side_effect = [READ, joined("muted")]
        with self.assertRaises(ValueError):
            self.bind([4, 567, 8, 10])
        self.assertIsNone(self.port.bound)

    def test_no_identity_on_first_read(self):
        self.run.side_effect = [READ, self.entry()[1]]
        with self.assertRaises(ValueError):
            self.bind()
        self.assertIsNone(self.port.bound)

    def test_missing_entry_history(self):
        def snapshot(timeout):
            self.audio.entry_ids.clear()
            return self.snapshot.return_value
        self.snapshot.side_effect = snapshot
        with self.assertRaises(ValueError):
            self.bind()
        self.assertIsNone(self.port.bound)

    def test_no_baseline_value(self):
        self.bind()
        for args in [[], ["--baseline"], ["--baseline", ""]]:
            with self.assertRaisesRegex(ValueError, "baseline"):
                self.port.run(args, NUMBER.encode(), time.monotonic() + 4)
        self.run.assert_not_called()

    def test_arm_checks_pin(self):
        self.port.pinned = lambda path: False
        with self.assertRaises(ValueError):
            self.port.arm(self.audio)

    def test_snapshot_requires_pin(self):
        import hashlib
        from pathlib import Path
        import tempfile
        from synthetics.zoom_observer import snapshot
        with tempfile.TemporaryDirectory() as root:
            path = Path(root).resolve() / "helper"
            path.write_bytes(b"fixture")
            path.chmod(0o700)
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            self.run.reset_mock()
            self.run.side_effect = None
            self.run.return_value = subprocess.CompletedProcess([], 0, b"[4,567,8]")
            with patch.object(zoom_launch.sys, "platform", "darwin"):
                self.assertEqual(snapshot(path, digest, 1), [4, 567, 8])
                self.assertEqual(self.run.call_args.args[0], [str(path)])
                self.assertLessEqual(self.run.call_args.kwargs["timeout"], 1)
                path.write_bytes(b"replacement")
                with self.assertRaises(ValueError):
                    snapshot(path, digest, 1)
            self.run.assert_called_once()

    def test_launch_date_is_not_native_start(self):
        self.audio.baseline = BASE.replace("_567", "_890")
        self.run.side_effect = self.entry(890)
        mic = self.bind()
        self.run.return_value = self.answer(pid=4, pid_started=890, window_id=10)
        self.assertTrue(mic("unmute"))

    def test_reject_launch_date_as_native_start(self):
        self.audio.baseline = BASE.replace("_567", "_890")
        self.run.side_effect = self.entry(890)
        mic = self.bind()
        self.run.return_value = self.answer(pid=4, pid_started=567, window_id=10)
        self.assertFalse(mic("unmute"))

    def test_mismatched_initial_read(self):
        self.run.side_effect = [receipt(pressed=False, audio_state="not_joined",
                                        pid=4, pid_started=567, window_id=8), self.entry()[1]]
        with self.assertRaises(ValueError):
            self.bind()

    def test_public_stage_requires_exactly_one_running_copy(self):
        for copies in ("", "4_567,5_678"):
            self.run.side_effect = [receipt(baseline=BASE.replace("4_567", copies))]
            self.assertIsNone(noteling_audio.prepare(NUMBER, EXE, enabled=True))

    def test_baseline_ids_include_non_normal_windows(self):
        self.audio.baseline = BASE.replace("8,9", "8,9,10")
        with self.assertRaises(ValueError):
            self.bind()
