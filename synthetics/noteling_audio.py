"""One managed Zoom entry via Noteling 0.10.44. Worker rollout disabled."""
from __future__ import annotations

import json
import os
import re
import secrets
import subprocess


def prepare(number: str, executable: str, *, enabled: bool = False):
    """Before dispatch, with a trusted operator-selected binary, never request data."""
    if (enabled is not True or type(executable) is not str or not os.path.isabs(executable)
            or type(number) is not str or not re.fullmatch("[0-9]{9,11}", number)):
        return None
    audio = _Audio(number, executable)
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
        self.dialog = False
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
        return mic

    def ensure_muted(self):
        if self.next_step != "muted":
            return False
        self.next_step = None
        report = self._call("muted")
        return (report.get("state_after") == "muted"
                and type(report.get("pressed")) is bool
                and report.get("state_before") == ("unmuted" if report["pressed"] else "muted"))

    def leave(self):
        self.next_step = None
        if not self.can_leave:
            return False
        self.can_leave = False
        report = self._call("left")
        return report.get("pressed") is True and report.get("state_after") == "left"
