"""Offline: execute copies with compiler/signature tools replaced by stubs."""
import os
import sys
from pathlib import Path
import subprocess
import tempfile
import unittest

SRC = Path(__file__).resolve().parents[1] / "helpers/deskhand4"
NAME = "Developer ID Application: Fixture Person (99ABCD1234)"
ID = 'identifier "local.synthetics.deskhand4"'
ANCHOR = "anchor apple generic"
OU = "certificate leaf[subject.OU] = 99ABCD1234"
LEAF = "certificate leaf[field.1.2.840.113635.100.6.1.13] /* exists */"
CA = "certificate 1[field.1.2.840.113635.100.6.2.6] /* exists */"
DR = " and ".join([ID, ANCHOR, CA, LEAF, OU])


@unittest.skipUnless(Path("/bin/zsh").exists(), "macOS helper")
class Signing(unittest.TestCase):
    def setUp(self):
        self.addCleanup(os.umask, os.umask(0o022))
        temp = tempfile.TemporaryDirectory(dir=os.getcwd())
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.app = self.root / "out dir/Deskhand 4.app"
        self.pin = self.app.parent / "first.dr"
        self.log = self.root / "log"
        for name in ("build.sh", "check_dr.py"):
            if (SRC / name).exists():
                code = (SRC / name).read_text().replace("/usr/bin/python3", sys.executable).replace("/usr/bin/codesign", str(self.root / "codesign"))
                (self.root / name).write_text(code)
        (self.root / "Info.plist").touch()
        (self.root / "Viewer.plist").touch()
        for name, script in {
            "swiftc": '''printf '%s ' "$@" >> "$LOG"; while [ "$1" != -o ]; do shift; done
printf '#!/bin/sh\\necho selftest >> "$LOG"\\n' > "$2"
chmod +x "$2"''',
            "lipo": '''printf 'lipo ' >> "$LOG"; cp "$2" "$5"''',
            "codesign": '''printf '<%s>' "$@" >> "$LOG"; echo >> "$LOG"
if [ "$1" = -dr- ]; then printf 'Executable=fake\\ndesignated => %s\\n' "$DR" >&2; fi
if [ "$3" = -R ]; then exit "$RESULT"; fi''',
        }.items():
            stub = self.root / name
            stub.write_text("#!/bin/sh\n" + script + "\n")
            stub.chmod(0o700)

    def build(self, *args, dr=DR, result=0):
        return subprocess.run(
            ["/bin/zsh", self.root / "build.sh", self.app.parent, *args],
            env=dict(PATH=f"{self.root}:/usr/bin:/bin", LOG=str(self.log), DR=dr, RESULT=str(result)),
            capture_output=True, text=True)

    def test_fixture(self):
        p = self.build()
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("<--sign><->", self.log.read_text())
        self.assertFalse(self.pin.exists())

    def test_both_kinds_of_mac(self):
        p = self.build()
        self.assertEqual(p.returncode, 0, p.stderr)
        log = self.log.read_text()
        for arch in ("arm64", "x86_64"):
            self.assertEqual(log.count("-target %s-apple-macos14.0 " % arch), 2)
        self.assertEqual(log.count("lipo "), 2)
        self.assertEqual([x.name for x in (self.app / "Contents/MacOS").iterdir()], ["Deskhand"])

    def test_inside_out(self):
        p = self.build(NAME)
        self.assertEqual(p.returncode, 0, p.stderr)
        signs = [line for line in self.log.read_text().splitlines() if '<--sign>' in line]
        self.assertEqual(len(signs), 2)
        self.assertIn('local.synthetics.deskhand4.viewer', signs[0])
        self.assertTrue(signs[0].endswith('/Contents/Helpers/AgendaViewer.app>'))
        self.assertTrue(signs[1].endswith('/Deskhand 4.app>'))

    def test_first(self):
        p = self.build(NAME)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn(f"<--sign><{NAME}>", self.log.read_text())
        self.assertIn(DR, p.stdout)
        self.assertEqual(self.pin.read_text(), DR + "\n")

    def test_exact_cn(self):
        p = self.build(NAME)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn(f'<-R><=certificate leaf[subject.CN] = "{NAME}">', self.log.read_text())

    def test_pin_exists(self):
        self.pin.parent.mkdir()
        self.pin.write_text("original")
        self.assertNotEqual(self.build(NAME).returncode, 0)
        self.assertEqual(self.pin.read_text(), "original")
        self.assertNotIn("selftest", self.log.read_text())

    def test_old_identity(self):
        p = self.build(NAME.replace("Developer ID Application", "Apple Development"))
        self.assertNotEqual(p.returncode, 0)
        self.assertFalse(self.log.exists())

    def test_short_team(self):
        self.assertNotEqual(self.build(NAME.replace("1234", "123")).returncode, 0)
        self.assertFalse(self.log.exists())

    def test_quoted(self):
        p = self.build(NAME, dr=DR.replace("99ABCD1234", '"99ABCD1234"'))
        self.assertEqual(p.returncode, 0, p.stderr)

    def test_partial(self):
        p = self.build("Developer ID Application: F")
        self.assertNotEqual(p.returncode, 0)
        self.assertFalse(self.log.exists())
        self.assertFalse(self.pin.exists())

    def test_wrong_later(self):
        saved = self.root / "saved"
        saved.write_text(DR)
        p = self.build(NAME, saved, dr=DR.replace("99ABCD1234", "99ABCD1235"))
        self.assertNotEqual(p.returncode, 0)
        self.assertNotIn("selftest", self.log.read_text())

    def test_wrong_saved(self):
        saved = self.root / "saved"
        saved.write_text(DR.replace("99ABCD1234", "99ABCD1235"))
        p = self.build(NAME, saved)
        self.assertNotEqual(p.returncode, 0)
        self.assertNotIn("selftest", self.log.read_text())

    def test_later(self):
        saved = self.root / "saved"
        saved.write_text(DR + "\n")
        p = self.build(NAME, saved, dr=" and ".join([ANCHOR, ID, CA, LEAF, OU]), result=3)
        self.assertNotEqual(p.returncode, 0)
        self.assertIn(f"<--verify><--strict><-R><={DR}><{self.app}>", self.log.read_text())
        self.assertNotIn("selftest", self.log.read_text())
        self.assertEqual(saved.read_text(), DR + "\n")

    def test_later_ok(self):
        saved = self.root / "saved"
        saved.write_text(DR + "\n")
        p = self.build(NAME, saved)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn(f"<-R><={DR}>", self.log.read_text())
        self.assertIn("selftest", self.log.read_text())
        self.assertFalse(self.pin.exists())

    def test_bad_pin(self):
        saved = self.root / "saved"
        saved.write_text("always\n")
        self.assertNotEqual(self.build(NAME, saved).returncode, 0)

    def test_bad_identity(self):
        self.assertNotEqual(self.build("").returncode, 0)


def refusal(dr):
    def test(self):
        p = self.build(NAME, dr=dr)
        self.assertNotEqual(p.returncode, 0)
        self.assertFalse(self.pin.exists())
        self.assertNotIn("selftest", self.log.read_text())
    return test


for case, value in {
    "wrong_first": DR.replace("99ABCD1234", "99ABCD1235"),
    "extra": DR + " and always",
    "hash": DR + ' and cdhash H"abcd"',
    "id": DR.replace("deskhand4", "deskhand"),
    "anchor": DR.replace(ANCHOR, "always"),
    "leaf": DR.replace(LEAF, "always"),
    "issuer": DR.replace(CA, "always"),
    "alternative": DR + " or always",
    "duplicate": DR + "\ndesignated => always",
}.items():
    setattr(Signing, "test_" + case, refusal(value))

if __name__ == "__main__":
    print(SRC, flush=True)
    unittest.main(verbosity=2)
