"""One managed Zoom entry via Noteling. Worker rollout disabled."""
from __future__ import annotations

import json
import logging
import os
import re
import secrets
import subprocess
import time


_LOG = logging.getLogger(__name__)
_MIC_REASONS = ("not_bound", "binding_left", "preflight", "not_recognized",
                "deadline_before_press")


def prepare(number: str, executable: str, *, enabled: bool = False):
    """Before dispatch, with a trusted operator-selected binary, never request data."""
    if (enabled is not True or type(executable) is not str or not os.path.isabs(executable)
            or type(number) is not str or not re.fullmatch("[0-9]{9,11}", number)):
        return None
    audio = _Audio(number, executable)
    # Native tokens allow zero or several copies. This rollout requires
    # exactly one already-running Zoom to track from before dispatch.
    baseline = audio._call("baseline").get("baseline")
    if not isinstance(baseline, str) or not re.fullmatch(
            r"b1\.[0-9]+\.[0-9]+_[0-9]+\.(?:[0-9]+(?:,[0-9]+)*)?\.[a-f0-9]{64}", baseline):
        return None
    audio.baseline = baseline
    return audio


class _Audio:
    """For one guard thread. Consume each step before entering the subprocess."""

    def __init__(self, number, executable):
        self.number = number.encode("ascii")
        self.executable = executable
        self.next_step = "audio"
        self.entry_ids = []
        self.dialog = False
        self.entry_muted = False
        self.mic_outcome = None
        self.can_leave = False

    def _call(self, op, *, startup_timeout=None):
        args = [self.executable, "--ensure", op, "--profile", "zoom", "--json"]
        if op != "baseline":
            args.extend(["--baseline", self.baseline, "--number-stdin"])
            if op != "audio":
                args.extend(["--token", secrets.token_hex(32)])
        try:
            result = subprocess.run(args, input=b"" if op == "baseline" else self.number,
                                    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                    timeout=15 if startup_timeout is None else startup_timeout,
                                    check=False)
            # Exit 12 is also used for ambiguity. Don't even attempt leave
            # until a complete no-press transition receipt disambiguates it.
            if result.returncode == 12:
                self.can_leave = False
            report = json.loads(result.stdout)
        except (OSError, ValueError, subprocess.SubprocessError, RecursionError):
            return {}
        if isinstance(report, dict) and report.get("reason") == "app_ambiguous":
            self.can_leave = False
            return {}
        code = result.returncode
        if (code == 20 and isinstance(report, dict) and type(report.get("exit")) is int
                and report["exit"] == code and report.get("ok") is False
                and report.get("reason") == "ensure_busy"):
            _LOG.warning("Noteling %s: ensure_busy", op)
            # The lock refusal can precede binding. Never consume its state fields.
            if (op == "left" and report.get("pressed", False) is False
                    and "state_after" not in report and not report.get("error")):
                return {"exit": 20}
            return {}
        # Only pre-binding startup misses may be polled. No partial
        # transition, ambiguous reply or native error qualifies.
        if (startup_timeout is not None and op == "audio" and code == 3
                and isinstance(report, dict) and type(report.get("exit")) is int
                and report["exit"] == code and report.get("ok") is False
                and report.get("reason") in ("no_app", "no_meeting")
                and report.keys() <= {"exit", "ok", "reason", "seen"}):
            return report
        if (not isinstance(report, dict) or type(report.get("exit")) is not int
                or report["exit"] != code or report.get("ok") is not (code == 0)
                or (op != "baseline" and report.get("binding") != "verified number")):
            return {}
        if op in ("audio", "audio_joined", "muted"):
            # Include the initial read and any state_changed/re-read pair.
            self.entry_ids.append({k: report[k] for k in
                                   ("pid", "pid_started", "window_id") if k in report})
        if code == 0 and not report.get("reason") and not report.get("error"):
            return report
        if op == "audio_joined" and (code, report.get("reason")) in (
                (12, "state_changed"), (13, "no_readback")):
            return report
        return {}

    @staticmethod
    def _not_joined(read):
        return (read.get("pressed") is False and read.get("audio_state") == "not_joined"
                and "state_before" not in read and "state_after" not in read)

    def observe_startup(self, timeout):
        """Read only. Never advance the one-shot chain or authorize a press."""
        if self.next_step != "audio":
            return "stop"
        read = self._call("audio", startup_timeout=timeout)
        if read.get("exit") == 3:
            return "waiting"
        return "ready" if self._not_joined(read) else "stop"

    def audio_state(self):
        if self.next_step != "audio":
            return "unknown"
        self.next_step = None
        read = self._call("audio")
        if read.get("pressed") is False:
            if self._not_joined(read):
                self.next_step = "audio_joined"
                return "not_joined"
            if read.get("audio_state") == "joined":
                return "joined"
        return "unknown"

    def ensure_audio_joined(self):
        if self.next_step != "audio_joined":
            return "unknown"
        self.next_step = None
        self.can_leave = True
        report = self._call("audio_joined")
        if report.get("exit") == 13:
            self.dialog = True
            self.can_leave = False
            return "unknown"
        if report.get("exit") == 12:
            if (report.get("pressed") is not False or report.get("error") is not None
                    or report.get("audio_state") != "not_joined"
                    or report.get("state_before") != "not_joined" or "state_after" in report):
                return "unknown"
            self.can_leave = True
            # No press; state_changed carries the old state, not a mic receipt.
            report = self._call("audio")
            if report.get("pressed") is not False:
                return "unknown"
        mic = report.get("state_after")
        if (report.get("audio_state") != "joined" or mic not in ("muted", "unmuted")
                or type(report.get("pressed")) is not bool
                or report.get("state_before") != ("not_joined" if report["pressed"] else mic)):
            return "unknown"
        if mic == "unmuted":
            self.next_step = "muted"
        self.entry_muted = mic == "muted"
        return mic

    def ensure_muted(self):
        if self.next_step != "muted":
            return False
        self.next_step = None
        report = self._call("muted")
        self.entry_muted = (report.get("state_after") == "muted"
                and type(report.get("pressed")) is bool
                and report.get("state_before") == ("unmuted" if report["pressed"] else "muted"))
        return self.entry_muted

    def bind_speech(self, launch, run):
        """After verified muted entry, under worker ownership only.

        run(args, stdin_bytes, absolute_deadline) is a trusted synchronous
        port, not subprocess.run. It must verify the pinned helper, enforce
        the *outer* deadline (including startup), wait for quiescence and
        return (authenticated JSON object, independent readback binding).
        Never treat a generic helper receipt as proof of continuity.
        The public-test observer is not enabled by default.
        """
        from .floorzoom import BoundZoom
        number = self.number.decode("ascii")
        if (not self.entry_muted or not self.can_leave or type(launch) is not dict
                or launch.get("session") != self.baseline or launch.get("number") != number
                or launch.get("mode") != "verified number"):
            raise ValueError("unverified speech binding")

        def ensure(digits, session, action, deadline):
            self.mic_outcome = "unknown"
            target = {"mute": "muted", "unmute": "unmuted"}.get(action)
            if (not target or not self.can_leave or session != self.baseline
                    or digits.encode("ascii") != self.number or time.monotonic() >= deadline):
                return None
            args = ["--ensure", target, "--profile", "zoom", "--json",
                    "--mic-only", "--deadline", "2", "--baseline", session,
                    "--number-stdin", "--token", secrets.token_hex(32)]
            report, binding = run(args, self.number, deadline)
            if not isinstance(report, dict):
                return None
            code = report.get("exit")
            if code == 12 or report.get("reason") == "app_ambiguous":
                self.can_leave = False
                return None
            if type(code) is not int:
                return None
            if code and report.get("ok") is False:
                self.mic_outcome = {20: "ensure_busy", 21: "mic_only_refused",
                                    11: "binding_mismatch", 13: "no_readback"}.get(code, "unknown")
                if code == 21:
                    reason = report.get("reason")
                    _LOG.warning("Noteling mic_only_refused: %s",
                                 reason if reason in _MIC_REASONS else "other")
                elif code == 20:
                    _LOG.warning("Noteling mic: ensure_busy")
                return None
            opposite = "muted" if target == "unmuted" else "unmuted"
            if (code or report.get("ok") is not True or report.get("reason") is not None
                    or report.get("error") is not None or report.get("binding") != "verified number"
                    or type(report.get("pressed")) is not bool or report.get("state_after") != target
                    or report.get("state_before") != (opposite if report["pressed"] else target)
                    or type(binding) is not dict or binding.get("session") != session
                    or binding.get("number") != digits or binding.get("mode") != "verified number"
                    or not all(binding.get(k) is True for k in ("exclusive", "continuous", "unique"))
                    or time.monotonic() >= deadline):
                return None
            self.mic_outcome = target
            return dict(binding, verified=True, state=BoundZoom.targets[action])

        self.speech_mic = BoundZoom.from_launch(number, launch, ensure)
        from .zoom_observer import OUTER_SECONDS
        self.speech_mic.budget = OUTER_SECONDS
        return self.speech_mic

    def leave(self):
        self.next_step = None
        if not self.can_leave:
            return False
        self.can_leave = False
        for delay in (0, 0.25, 0.5):
            if delay:
                time.sleep(delay)
            report = self._call("left")
            if report.get("exit") != 20:
                return report.get("pressed") is True and report.get("state_after") == "left"
        return False
