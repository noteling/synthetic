"""Public avatar appearance: permanent identity, owner controls, bounded export; temporary homes only."""

import contextlib
import io
import json
import os
import stat
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from synthetics import appearance, authority, cli, doctor, floorpersona, satchel
from synthetics.store import Store


class AppearanceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.home = self.root / "employee"
        with Store(self.home) as store:
            self.identity = store.initialize("Aster", "Engineer", purpose="Maintain the assigned product.")
        self.env = {k: v for k, v in os.environ.items() if k not in (authority.SESSION_ENV, authority.HOME_ENV)}
        self.clean = mock.patch.dict(os.environ, self.env, clear=True)
        self.clean.start()
        self.addCleanup(self.clean.stop)

    def command(self, *args, session=False, home=None):
        env = dict(self.env)
        if session:
            if not hasattr(self, "session_run"):
                with Store(self.home) as store:
                    self.session_run = store.run_begin()["id"]
            env.update({authority.SESSION_ENV: self.session_run, authority.HOME_ENV: str(self.home)})
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, env, clear=True), contextlib.redirect_stdout(out), \
                contextlib.redirect_stderr(err):
            code = cli.main(["--home", str(home or self.home), "appearance", *args])
        return code, out.getvalue(), err.getvalue()

    def test_default_survives_restart_rename_and_home_relocation_without_writes(self):
        expected = appearance.default(self.identity["id"])
        files = lambda: sorted(p.name for p in self.home.iterdir() if not p.name.endswith(("-shm", "-wal")))
        before = files()  # SQLite side files of a read-only WAL reader hold no data (as in test_doctor)
        first = appearance.show(self.home)
        self.assertEqual(first, {"configured": False, "valid": True, "source": "default", "appearance": expected})
        self.assertEqual(files(), before)
        self.assertFalse(appearance.path(self.home).exists())
        with Store(self.home) as store:
            store.db.execute("UPDATE identity SET data=?", (json.dumps(dict(self.identity, name="Renamed")),))
        self.assertEqual(appearance.show(self.home)["appearance"], expected)
        moved = self.root / "moved"
        self.home.rename(moved)
        self.assertEqual(appearance.show(moved)["appearance"], expected)

    def test_set_normalizes_color_and_persists_private_file_then_reset(self):
        code, out, err = self.command("set", "--accent", "#a1b2c3")
        self.assertEqual((code, err), (0, ""))
        expected = {"v": 1, "style": "robot", "accent": "#A1B2C3"}
        self.assertEqual(json.loads(out)["appearance"], expected)
        self.assertEqual(stat.S_IMODE(appearance.path(self.home).stat().st_mode), 0o600)
        self.assertEqual(json.loads(appearance.path(self.home).read_text()), expected)
        code, out, _ = self.command("show")
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["appearance"], expected)
        code, out, _ = self.command("reset")
        self.assertEqual(code, 0)
        self.assertTrue(json.loads(out)["removed"])
        self.assertEqual(json.loads(out)["appearance"], appearance.default(self.identity["id"]))
        self.assertFalse(appearance.path(self.home).exists())

    def test_invalid_set_leaves_previous_valid_override(self):
        appearance.set_config(self.home, "#123456")
        previous = appearance.path(self.home).read_bytes()
        code, _, err = self.command("set", "--accent", "red")
        self.assertEqual(code, 1)
        self.assertIn("#RRGGBB", err)
        self.assertEqual(appearance.path(self.home).read_bytes(), previous)

    def test_schema_rejects_private_fields_versions_styles_and_large_values(self):
        good = {"v": 1, "style": "robot", "accent": "#123456"}
        bad = (None, [], {}, dict(good, v=True), dict(good, v=1.0), dict(good, v=2),
               dict(good, style="image"), dict(good, style={}), dict(good, accent="red"),
               dict(good, accent="#1234567"), dict(good, accent="x" * 5000),
               dict(good, path="PRIVATE-PATH"), dict(good, persona="PRIVATE-NOTES"))
        for value in bad:
            with self.subTest(value=str(value)[:60]), self.assertRaises(appearance.AppearanceError):
                appearance.validate(value)

    def test_invalid_files_fall_back_with_safe_visible_diagnostic(self):
        expected = appearance.default(self.identity["id"])
        for bad in (b'{"v": 1, "style": "robot", "accent": "SECRET-INVALID-COLOR"}',
                    b'{"SECRET-PRIVATE-KEY": "SECRET-PRIVATE-VALUE"}', b'not json SECRET-PAYLOAD',
                    b' ' * (appearance.MAX_BYTES + 1), b'[' * appearance.MAX_BYTES, b'\xff'):
            with self.subTest(bad=bad[:30]):
                appearance.path(self.home).write_bytes(bad)
                result = appearance.show(self.home)
                self.assertFalse(result["valid"])
                self.assertEqual(result["source"], "default")
                self.assertEqual(result["appearance"], expected)
                self.assertNotIn("SECRET", json.dumps(result))
                code, out, _ = self.command("show")
                self.assertEqual(code, 0)
                self.assertIn("warning", json.loads(out))
        report = doctor.diagnose(self.home, launchd=lambda label: (False, None))
        self.assertIn("appearance_invalid", {finding["code"] for finding in report["findings"]})
        self.assertEqual(report["appearance"]["appearance"], expected)

    def test_missing_or_unreadable_file_never_creates_config(self):
        missing = self.root / "missing"
        self.assertEqual(appearance.effective(missing, self.identity["id"]), appearance.default(self.identity["id"]))
        self.assertFalse(missing.exists())
        # A directory at the exact file name is an unreadable override, not a reason to stop the meeting.
        appearance.path(self.home).mkdir()
        result = appearance.show(self.home)
        self.assertFalse(result["valid"])
        self.assertIn("must be a regular file", result["warning"])

    def test_fifo_and_symlink_are_refused_without_opening_private_targets(self):
        target = appearance.path(self.home)
        os.mkfifo(target)
        with mock.patch("synthetics.appearance.os.open", side_effect=AssertionError("must not open FIFO")):
            self.assertFalse(appearance.describe(self.home, self.identity["id"])["valid"])
        target.unlink()
        private = self.root / "private.json"
        private.write_text('{"v":1,"style":"robot","accent":"#000000"}')
        target.symlink_to(private)
        with mock.patch("synthetics.appearance.os.open", side_effect=AssertionError("must not open symlink")):
            result = appearance.describe(self.home, self.identity["id"])
        self.assertFalse(result["valid"])
        self.assertEqual(result["appearance"], appearance.default(self.identity["id"]))
        private.unlink()
        self.assertFalse(appearance.describe(self.home, self.identity["id"])["valid"])  # dangling link too

    def test_owner_only_cli_mutations_before_config_write(self):
        appearance.set_config(self.home, "#123456")
        previous = appearance.path(self.home).read_bytes()
        for args in (("set", "--accent", "#ABCDEF"), ("reset",)):
            code, _, err = self.command(*args, session=True)
            self.assertEqual(code, 1)
            self.assertIn("owner_only", err)
            self.assertEqual(appearance.path(self.home).read_bytes(), previous)

    def test_commands_on_unknown_home_do_not_create_one(self):
        missing = self.root / "missing"
        for args in (("show",), ("set", "--accent", "#123456"), ("reset",)):
            code, _, _ = self.command(*args, home=missing)
            self.assertEqual(code, 1)
            self.assertFalse(missing.exists())

    def test_floor_exports_only_validated_appearance_without_persona_changes(self):
        with Store(self.home) as store:
            store.memory_put(self.identity["id"], "private", "SECRET-PRIVATE-MEMORY", source="test")
            before = floorpersona.build(store, "Join the discussion")
            expected = appearance.default(self.identity["id"])
            self.assertEqual(before["ready"]["appearance"], expected)
            self.assertFalse(appearance.path(self.home).exists())
            appearance.set_config(self.home, "#ABCDEF")
            after = floorpersona.build(store, "Join the discussion")
            self.assertEqual(after["ready"]["appearance"], {"v": 1, "style": "robot", "accent": "#ABCDEF"})
            self.assertEqual(before["ready"]["persona"], after["ready"]["persona"])
            self.assertEqual(before["brief"], after["brief"])
            appearance.path(self.home).write_text('{"v":1,"style":"robot","accent":"#123456",'
                                                  '"path":"SECRET-PRIVATE-PATH"}')
            fallback = floorpersona.build(store, "Join the discussion")["ready"]
            self.assertEqual(fallback["appearance"], expected)
            self.assertNotIn("SECRET", json.dumps(fallback))
            self.assertEqual(set(fallback), set(floorpersona.READY_KEYS))

    def test_satchel_archives_and_recreates_the_same_appearance(self):
        appearance.set_config(self.home, "#A1B2C3")
        out = self.root / "archives"
        out.mkdir()
        result = satchel.extract(self.home, out)
        archive = result["archive"]
        with tarfile.open(archive) as bundle:
            saved = json.loads(bundle.extractfile("config/appearance.json").read())
        self.assertEqual(saved, appearance.effective(self.home, self.identity["id"]))
        new_home = self.root / "recreated"
        satchel.recreate(archive, new_home, source_lost=True, attest="Synthetic fixture restoration")
        self.assertEqual(appearance.show(new_home)["appearance"], saved)


if __name__ == "__main__":
    unittest.main()
