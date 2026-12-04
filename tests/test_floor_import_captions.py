"""#172 slice 2: floor import of the caption files meeting tools export (.vtt from Zoom and Teams, .srt). Codex GO and
rulings 1-6 event-ffbd4b78 (12-04). Temp homes only; fail-first on 6cfaeee6 (slice 1 imports every non-empty line,
header, cue numbers and timing lines included)."""

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from synthetics import floorimport
from synthetics import floorjournal as fj
from synthetics.store import SESSION_ENV, Store

OWNER_ENV = {k: v for k, v in os.environ.items() if k not in (SESSION_ENV, "SYNTHETICS_HOME")}

ZOOM = """WEBVTT

1
00:00:01.000 --> 00:00:04.500
David Lu: we ship the beta on Friday

2
00:00:05.000 --> 00:00:08.000
Ann Lee: I'll write the release notes
and send them round

3
00:00:09.000 --> 00:00:10.000
Ann Lee: Monday at the latest
"""
ZOOM_HEARD = [(5, "David Lu: we ship the beta on Friday"),
              (9, "Ann Lee: I'll write the release notes and send them round"),
              (14, "Ann Lee: Monday at the latest")]

TEAMS = """WEBVTT

NOTE produced by Teams
spanning two lines

4e2f6c1a-0000-4c1e-9a2b-0123456789ab/12-0
00:00:01.120 --> 00:00:03.400
<v Ann Lee>We ship the beta</v>

4e2f6c1a-0000-4c1e-9a2b-0123456789ab/13-0
00:00:03.400 --> 00:00:06.000 align:start position:10%
<v Ann Lee>on Friday, if QA &amp; docs</v>
<v Ann Lee>are done.</v>

STYLE
::cue { color: lime }

00:00:06.000 --> 00:00:08.000
<v.loud Bob Ray><c.yellow>Agreed</c> <i>completely</i> <00:00:07.000>yes</v>

00:00:08.000 --> 00:00:09.000
<v Bob Ray></v>

00:00:09.000 --> 00:00:10.000
<v Ann Lee>Thanks</v> <v Bob Ray>Bye</v>

REGION
id:fred width:40%
"""
TEAMS_HEARD = [(8, "Ann Lee: We ship the beta"),
               (12, "Ann Lee: on Friday, if QA & docs are done."),
               (19, "Bob Ray: Agreed completely yes"),
               (25, "Ann Lee: Thanks Bob Ray: Bye")]

SRT = """1
00:00:01,000 --> 00:00:04,000
David Lu: we ship the beta on Friday

2
00:00:05,000 --> 00:00:08,000
<i>Ann Lee:</i> I'll write
<font color="#ffffff">the release notes</font>

3
00:00:09,000 --> 00:00:10,000
"""
SRT_HEARD = [(3, "David Lu: we ship the beta on Friday"), (7, "Ann Lee: I'll write the release notes")]

PLAIN = ["David: we ship the beta on Friday", "", "  Ann: I'll write the release notes  ",
         "00:00:01.000 --> 00:00:02.000", "Note: WEBVTT is a format", "L" * 2500]


def slice1_read(data):
    """The slice-1 reader (6cfaeee6 floorimport.read_transcript after decoding), kept here as the golden."""
    text = data.decode("utf-8")
    if text.startswith("﻿"):
        text = text[1:]
    out, count = [], 0
    for number, line in enumerate(text.split("\n"), 1):
        line = line.rstrip("\r")
        if not line.strip():
            continue
        count += 1
        for start in range(0, len(line), 2000):
            out.append((number, line[start:start + 2000]))
    return out, count


class Base(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.home = self.root / "vesper"
        with Store(self.home) as store:
            store.initialize("Vesper", "maintainer")
        env = mock.patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop(SESSION_ENV, None)

    def file(self, name, text=None, raw=None):
        path = self.root / name
        if raw is not None:
            path.write_bytes(raw)
        else:
            path.write_text(text, encoding="utf-8")
        return path

    def imp(self, path, meeting="m1"):
        return floorimport.import_transcript(self.home, str(path), meeting, env=OWNER_ENV)

    def heard(self, meeting="m1"):
        return [(l["t"], l["text"]) for l in fj.lines(self.home, meeting) if l["op"] == "heard"]

    def begin(self, meeting="m1"):
        return fj.lines(self.home, meeting)[0]

    def events(self):
        with Store(self.home) as store:
            return [json.loads(r["data"]) for r in store.db.execute("SELECT data FROM events ORDER BY seq")]

    def audits(self):
        with Store(self.home) as store:
            rows = store.db.execute("SELECT action, data FROM audit ORDER BY seq").fetchall()
        return [(r["action"], json.loads(r["data"])) for r in rows if r["action"].startswith("floor.")]


class C1Captions(Base):
    def test_zoom_vtt_speech_only_with_source_lines(self):
        result = self.imp(self.file("zoom.vtt", ZOOM))
        self.assertEqual(self.heard(), ZOOM_HEARD)
        begin = self.begin()
        self.assertEqual((begin["format"], begin["transcript_lines"]), ("vtt", 11))   # non-empty source lines
        self.assertEqual((result["format"], result["heard_lines"]), ("vtt", 3))
        self.assertEqual(json.loads([e for e in self.events() if e.get("source") == floorimport.SOURCE][0]["body"])
                         ["lines"], [2, 4])
        imported = [d for a, d in self.audits() if a == "floor.imported"]
        self.assertEqual(imported[0]["format"], "vtt")
        for _, line in ZOOM_HEARD:
            self.assertNotIn(line.split(": ", 1)[1], json.dumps(self.audits()))
            self.assertNotIn(line.split(": ", 1)[1], json.dumps(result))

    def test_teams_vtt_voices_notes_styles_tags(self):
        self.imp(self.file("teams.vtt", TEAMS))
        self.assertEqual(self.heard(), TEAMS_HEARD)
        self.assertTrue(all(l["speaker"] == fj.ROOM for l in fj.lines(self.home, "m1") if l["op"] == "heard"))

    def test_srt(self):
        result = self.imp(self.file("call.srt", SRT))
        self.assertEqual(self.heard(), SRT_HEARD)
        self.assertEqual((self.begin()["format"], result["format"]), ("srt", "srt"))

    def test_crlf_bom_and_upper_case_extension(self):
        raw = ("﻿" + ZOOM.replace("\n", "\r\n")).encode("utf-8")
        self.imp(self.file("ZOOM.VTT", raw=raw))
        self.assertEqual(self.heard(), ZOOM_HEARD)
        self.imp(self.file("crlf.srt", raw=SRT.replace("\n", "\r\n").encode("utf-8")), meeting="m2")
        self.assertEqual(self.heard("m2"), SRT_HEARD)

    def test_header_lines_and_long_cue_split(self):
        text = "WEBVTT - Zoom export\nKind: captions\nLanguage: en\n\n00:01.000 --> 00:02.000\n" + "w" * 2500 + "\n"
        self.imp(self.file("long.vtt", text))
        self.assertEqual([(t, len(s)) for t, s in self.heard()], [(6, 2000), (6, 500)])


class C2Refusals(Base):
    def refused(self, code, path, fragment=None):
        before = len(self.events())
        with self.assertRaises(floorimport.ImportRefused) as cm:
            self.imp(path)
        self.assertEqual(cm.exception.code, code)
        if fragment:
            self.assertIn(fragment, str(cm.exception))
        self.assertEqual(len(self.events()), before)
        self.assertFalse((self.home / "meetings" / "m1").exists())             # never half imported
        self.assertEqual([d["code"] for a, d in self.audits() if a == "floor.refused"][-1], code)
        return cm.exception

    def test_extension_and_content_disagree(self):
        self.refused("format_mismatch", self.file("a.txt", ZOOM), "content is a WebVTT file")
        self.refused("format_mismatch", self.file("b.txt", SRT), "content is an SRT file")
        self.refused("format_mismatch", self.file("c.vtt", "David: hello\n"), "says a WebVTT file")
        self.refused("format_mismatch", self.file("d.srt", "David: hello\n"), "says an SRT file")
        self.refused("format_mismatch", self.file("e.vtt", SRT), "content is an SRT file")
        self.refused("format_mismatch", self.file("f.srt", ZOOM), "content is a WebVTT file")

    def test_malformed_cue_refuses_the_whole_file(self):
        self.refused("bad_transcript", self.file("a.vtt", ZOOM + "\njust some words\n"), "line 16")
        self.refused("bad_transcript", self.file("b.vtt", "WEBVTT\n\n00:00:01 --> 00:00:02\nhi\n"), "line 3")
        self.refused("bad_transcript", self.file("c.srt", SRT + "\n4\nno timing here\n"), "line 13")
        self.refused("bad_transcript", self.file("d.srt", SRT + "\n00:00:11,000 --> 00:00:12,000\nhi\n"), "line 13")

    def test_no_spoken_cue(self):
        self.refused("bad_transcript", self.file("a.vtt", "WEBVTT\n\nNOTE nothing said\n"), "no spoken cue")
        self.refused("bad_transcript", self.file("b.srt", "1\n00:00:01,000 --> 00:00:02,000\n\n"), "no spoken cue")

    def test_line_cap_counts_source_lines(self):
        cue = "00:00:01.000 --> 00:00:02.000\nx\n\n"
        many = "WEBVTT\n\n" + cue * (floorimport.MAX_LINES // 2 + 1)
        self.refused("too_large", self.file("many.vtt", many))


class C3PlainTextUnchanged(Base):
    """Ruling 5: .txt (and any other extension) keeps the slice-1 reader byte for byte."""
    SHAPES = {
        "plain.txt": ("\n".join(PLAIN) + "\n").encode("utf-8"),
        "crlf.txt": ("\r\n".join(PLAIN) + "\r\n").encode("utf-8"),
        "bom.md": ("﻿" + "\n".join(PLAIN)).encode("utf-8"),
        "noext": "Ann: hi\n\n\nBob: hello -->\n".encode("utf-8"),
    }

    def test_golden_reader(self):
        for name, raw in self.SHAPES.items():
            data, out, count, fmt = floorimport.read_transcript(self.file(name, raw=raw))
            self.assertEqual((data, (out, count), fmt), (raw, slice1_read(raw), "txt"), name)

    def test_golden_journal_and_result(self):
        result = self.imp(self.file("plain.txt", raw=self.SHAPES["plain.txt"]))
        lines = [{k: v for k, v in l.items() if k not in ("at", "prev_sha256")} for l in fj.lines(self.home, "m1")]
        self.assertEqual(sorted(lines[0]), ["by", "handed_by", "meeting", "op", "source", "speaker",
                                            "transcript_bytes", "transcript_lines", "transcript_sha256"])
        self.assertEqual([(l["op"], l.get("t"), l.get("text")) for l in lines[1:]],
                         [("heard", 1, PLAIN[0]), ("heard", 3, PLAIN[2]), ("heard", 4, PLAIN[3]),
                          ("heard", 5, PLAIN[4]), ("heard", 6, "L" * 2000), ("heard", 6, "L" * 500),
                          ("end", None, None)])
        self.assertNotIn("format", result)
        self.assertNotIn("format", [d for a, d in self.audits() if a == "floor.imported"][0])


if __name__ == "__main__":
    unittest.main()
