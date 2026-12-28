"""Local credentials, operator CLI and adapter boundaries. Isolate both HOME and employee homes."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import shutil
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from synthetics import satchel, secretstore as secrets
from synthetics.cli import main
from synthetics.store import Store
from synthetics.telegram import TelegramConfig

VALUE = "123456:fixture_private_credential_A"
NEXT = "123456:fixture_private_credential_B"


class Credentials(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        env = patch.dict(os.environ, HOME=str(self.root), SYNTHETICS_SESSION_RUN="")
        env.start()
        self.addCleanup(env.stop)
        self.home = self.root / "ada"
        self.other = self.root / "lee"
        self.directory = self.root / ".config" / "synthetics-secrets"
        self.path = self.directory / "store.sqlite3"
        for home in (self.home, self.other):
            with Store(home) as store:
                store.initialize(home.name, "engineering")

    def cli(self, *args, stdin=b"", ok=True, home=None):
        out, err = io.StringIO(), io.StringIO()
        with patch("sys.stdin", io.TextIOWrapper(io.BytesIO(stdin))), redirect_stdout(out), redirect_stderr(err):
            status = main(["--home", str(home or self.home), *args])
        for value in (VALUE, NEXT):
            self.assertNotIn(value, out.getvalue() + err.getvalue())
        self.assertEqual(status, 0 if ok else 1, err.getvalue())
        return json.loads(out.getvalue()) if ok else err.getvalue()

    def create(self):
        return self.cli("secret", "create", "bot", "--stdin", stdin=(VALUE + "\r\n").encode())

    def use(self, home=None):
        return secrets.resolve("bot", home or self.home, secrets.TELEGRAM)

    def test_lifecycle_and_inventory_never_expose_values(self):
        self.assertEqual(self.create()["version"], 1)
        self.assertEqual(self.directory.stat().st_mode & 0o777, 0o700)
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        self.cli("secret", "create", "bot", "--stdin", stdin=NEXT.encode(), ok=False)
        self.cli("secret", "rotate", "absent", "--stdin", stdin=NEXT.encode(), ok=False)
        with self.assertRaises(secrets.SecretError):
            self.use()
        grant = self.cli("secret", "grant", "bot", "--telegram")
        self.assertEqual(self.cli("secret", "grant", "bot", "--telegram")["id"], grant["id"])
        self.assertEqual(self.use(), VALUE)
        self.cli("secret", "remove", "bot", ok=False)
        with patch("getpass.getpass", return_value=NEXT):
            self.assertEqual(self.cli("secret", "rotate", "bot")["version"], 2)
        self.assertEqual(self.use(), NEXT)
        self.assertEqual(self.cli("secret", "list")["grants"], [grant])
        self.cli("secret", "revoke", grant["id"])
        with self.assertRaises(secrets.SecretError):
            self.use()
        self.cli("secret", "remove", "bot")
        self.create()
        self.assertEqual(self.cli("secret", "access"), [])
        history = self.cli("secret", "audit")
        self.assertEqual([r["details"]["version"] for r in history if r["action"] == "resolve"], [2, 1])
        self.assertIn("denied", {r["action"] for r in history})
        self.assertNotIn("material", json.dumps(history))

    def test_same_purpose_does_not_authorize_a_second_credential(self):
        self.create()
        secrets.put("second", NEXT)
        for target in (dict(home=self.home), dict(role="engineering")):
            with self.subTest(target=target):
                if "role" in target:
                    secrets.add_member("engineering", self.home)
                grant = secrets.grant("bot", secrets.TELEGRAM, **target)
                self.assertEqual(self.use(), VALUE)
                with self.assertRaises(secrets.SecretError):
                    secrets.resolve("second", self.home, secrets.TELEGRAM)
                self.assertEqual(secrets.history()[0]["action"], "denied")
                secrets.revoke(grant["id"])

    def test_audit_can_reach_changes_beyond_the_last_hundred_resolutions(self):
        self.create()
        grant = secrets.grant("bot", secrets.TELEGRAM, home=self.home)
        for _ in range(101):
            self.use()
        page = self.cli("secret", "audit")
        self.assertEqual(len(page), 100)
        self.assertTrue(all(r["action"] == "resolve" for r in page))
        cursor = str(page[-1]["seq"])
        secrets.revoke(grant["id"])
        with self.assertRaises(secrets.SecretError):
            self.use()
        older = self.cli("secret", "audit", "--before", cursor)
        self.assertEqual([r["action"] for r in older], ["resolve", "grant", "create"])
        self.assertEqual(older[0]["seq"], page[-1]["seq"] - 1)
        changes = self.cli("secret", "audit", "--changes-only")
        self.assertEqual([r["action"] for r in changes], ["revoke", "grant", "create"])
        self.assertEqual(self.cli("secret", "audit", "--changes-only", "--before", cursor), older[1:])
        self.assertEqual(self.cli("secret", "audit", "--before", "1"), [])
        for invalid in ("0", "-1", str(2**63)):
            self.cli("secret", "audit", "--before", invalid, ok=False)

    def test_authorized_roles_are_explicit_and_revoked_independently_of_direct_access(self):
        self.create()
        grant = self.cli("secret", "grant", "bot", "--role", "engineering", "--telegram")
        # Both employees have this exact job title. Neither has membership.
        self.assertEqual(secrets.access(self.home), [])
        member = self.cli("secret", "add-member", "engineering")
        self.assertEqual(self.cli("secret", "add-member", "engineering")["id"], member["id"])
        self.assertEqual(secrets.access(self.home), [grant])
        self.assertEqual(self.use(), VALUE)
        with self.assertRaises(secrets.SecretError):
            self.use(self.other)
        with self.assertRaises(secrets.SecretError):
            secrets.resolve("bot", self.home, secrets.gateway_scope("a" * 64))
        self.cli("secret", "add-member", "engineering", home=self.other)
        direct = self.cli("secret", "grant", "bot", "--telegram", home=self.other)
        self.cli("secret", "revoke", member["id"])
        self.assertEqual(secrets.access(self.home), [])
        self.assertEqual(self.use(self.other), VALUE)
        self.cli("secret", "revoke", grant["id"])
        self.assertEqual(secrets.access(self.other), [direct])

    def test_session_fence_precedes_input_and_resolution(self):
        self.create()
        grant = self.cli("secret", "grant", "bot", "--telegram")
        with patch.dict(os.environ, SYNTHETICS_SESSION_RUN="run-test"), patch("getpass.getpass") as prompt:
            for args in (["create", "new"], ["rotate", "bot"], ["access"], ["list"], ["audit"],
                         ["grant", "bot", "--telegram"], ["add-member", "team"],
                         ["remove", "bot"], ["revoke", grant["id"]]):
                self.assertIn("refused", self.cli("secret", *args, ok=False))
            prompt.assert_not_called()
            with self.assertRaises(secrets.SecretError):
                self.use()
        self.assertEqual(self.use(), VALUE)

    def test_reject_bad_inputs_before_storage(self):
        for value in (b"", b"  ", b"one\ntwo", b"a\x00b", b"\xff", b"x" * (secrets.MAX_BYTES + 1)):
            self.cli("secret", "create", "bad", "--stdin", stdin=value, ok=False)
        for name in ("../outside", "two words", "a" * 65, VALUE):
            self.cli("secret", "create", name, "--stdin", stdin=VALUE.encode(), ok=False)
        self.assertFalse(self.path.exists())

    def test_concurrent_rotations_keep_each_version(self):
        self.create()
        secrets.grant("bot", secrets.TELEGRAM, home=self.home)

        def rotate(_):
            return secrets.put("bot", NEXT, rotate=True)["version"]

        with ThreadPoolExecutor(max_workers=4) as pool:
            versions = list(pool.map(rotate, range(8)))
        self.assertEqual(sorted(versions), list(range(2, 10)))
        self.assertEqual(self.use(), NEXT)

    def test_audit_failure_rolls_back_rotation_and_prevents_resolution(self):
        self.create()
        secrets.grant("bot", secrets.TELEGRAM, home=self.home)
        with patch.object(secrets, "_audit", side_effect=sqlite3.OperationalError(NEXT)):
            self.cli("secret", "rotate", "bot", "--stdin", stdin=NEXT.encode(), ok=False)
            with self.assertRaises(secrets.SecretError) as error:
                self.use()
            self.assertNotIn(NEXT, str(error.exception))
        self.assertEqual(self.use(), VALUE)
        self.assertEqual(secrets.inventory()["secrets"][0]["version"], 1)

    def test_home_overlap_and_links_are_rejected_before_creating_secrets(self):
        with patch.dict(os.environ, HOME=str(self.home / "workspace")):
            self.cli("secret", "create", "bot", "--stdin", stdin=VALUE.encode(), ok=False)
        self.assertFalse((self.home / "workspace" / ".config").exists())
        (self.root / ".config").symlink_to(self.home)
        self.cli("secret", "create", "bot", "--stdin", stdin=VALUE.encode(), ok=False)
        self.assertFalse((self.home / "synthetics-secrets").exists())

    def test_unsafe_paths_are_refused_without_chmod_or_replacement(self):
        self.create()
        self.path.chmod(0o644)
        self.cli("secret", "list", ok=False)
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o644)
        self.path.chmod(0o600)
        link = self.root / "saved"
        os.link(self.path, link)
        self.cli("secret", "rotate", "bot", "--stdin", stdin=NEXT.encode(), ok=False)
        self.path.unlink()
        self.path.symlink_to(link)
        self.cli("secret", "list", ok=False)
        self.path.unlink()
        link.rename(self.path)
        self.directory.chmod(0o755)
        self.cli("secret", "list", ok=False)
        self.directory.chmod(0o700)
        self.directory.rename(self.root / "saved")
        self.directory.symlink_to(self.root / "saved")
        self.cli("secret", "list", ok=False)

    def test_non_private_sqlite_side_files_are_refused_before_open(self):
        self.create()
        for suffix in ("-journal", "-wal", "-shm"):
            with self.subTest(suffix=suffix):
                side = self.path.with_name(self.path.name + suffix)
                side.touch()
                side.chmod(0o644)
                with patch.object(sqlite3, "connect") as connect:
                    self.assertIn("Unsafe secret store", self.cli("secret", "list", ok=False))
                    connect.assert_not_called()
                side.unlink()

    def test_rotation_and_removal_clear_old_material_even_when_sqlite_defaults_to_off(self):
        connect = sqlite3.connect

        def default_off(*args, **kwargs):
            db = connect(*args, **kwargs)
            db.execute("PRAGMA secure_delete=OFF")
            return db

        # Use overflow pages so overwriting a row in place cannot pass this check by accident.
        with patch.object(sqlite3, "connect", side_effect=default_off):
            secrets.put("bot", VALUE * 350)
            self.assertIn(VALUE.encode(), self.path.read_bytes())
            secrets.put("bot", NEXT * 350, rotate=True)
            self.assertNotIn(VALUE.encode(), self.path.read_bytes())
            self.assertIn(NEXT.encode(), self.path.read_bytes())
            secrets.remove("bot")
            self.assertNotIn(NEXT.encode(), self.path.read_bytes())

    def test_missing_sealed_copied_and_restored_homes_have_no_access(self):
        self.create()
        missing = self.root / "missing"
        self.cli("secret", "grant", "bot", "--telegram", home=missing, ok=False)
        self.assertFalse(missing.exists())
        self.cli("secret", "grant", "bot", "--telegram")
        self.cli("secret", "grant", "bot", "--telegram", "--role", "engineering")
        self.cli("secret", "add-member", "engineering")
        copy = self.root / "copy"
        shutil.copytree(self.home, copy)
        self.assertEqual(secrets.access(copy), [])
        with patch.object(satchel, "_label_loaded", return_value=False):
            archive = satchel.extract_move(self.home, self.root)["archive"]
            self.assertNotIn(VALUE.encode(), Path(archive).read_bytes())
            with self.assertRaises(secrets.SecretError):
                self.use()
            self.home.rename(self.root / "old")
            satchel.recreate(archive, self.home, from_move=True)
        self.assertEqual(secrets.access(self.home), [])
        self.cli("secret", "grant", "bot", "--telegram")
        self.assertEqual(self.use(), VALUE)

    def test_telegram_reference_is_exclusive_and_checked_on_each_load(self):
        self.create()
        init = ("telegram", "init", "--thread", "test", "--colleague", "owner", "--token-secret", "bot")
        self.cli(*init, ok=False)
        grant = self.cli("secret", "grant", "bot", "--telegram")
        path = Path(self.cli(*init)["config"])
        self.assertEqual(self.cli(*init)["config"], str(path))
        data = json.loads(path.read_text())
        self.assertNotIn("token_file", data)
        self.assertEqual(data["token_secret"], "bot")
        self.assertNotIn("resolve", [r["action"] for r in secrets.history()])
        config = TelegramConfig(path)
        self.assertEqual(config.load_token(), VALUE)
        secrets.put("bot", NEXT, rotate=True)
        self.assertEqual(config.load_token(), NEXT)
        secrets.revoke(grant["id"])
        with self.assertRaises(secrets.SecretError):
            config.load_token()
        with patch("synthetics.telegram.TelegramClient", side_effect=AssertionError("unexpected client")) as client:
            error = self.cli("telegram", "serve", ok=False)
            client.assert_not_called()
        self.assertIn("grant", error)
        self.assertIn("secret access", error)
        self.cli("telegram", "status")
        for file in self.home.rglob("*"):
            if file.is_file():
                for value in (VALUE, NEXT):
                    self.assertNotIn(value.encode(), file.read_bytes())
        path.write_text(json.dumps(dict(data, token_file="/unused")))
        with self.assertRaises(ValueError):
            TelegramConfig(path)

    def test_invalid_managed_telegram_token_is_rejected_without_disclosure(self):
        self.create()
        secrets.grant("bot", secrets.TELEGRAM, home=self.home)
        config = self.cli("telegram", "init", "--thread", "test", "--colleague", "owner", "--token-secret", "bot")
        secrets.put("bot", VALUE + "/getMe", rotate=True)
        with self.assertRaisesRegex(ValueError, "Invalid managed Telegram token") as error:
            TelegramConfig(config["config"]).load_token()
        self.assertNotIn(VALUE, str(error.exception))

    def gateway(self):
        import sys
        runtime = self.root / "runtime"
        runtime.write_text("#!" + sys.executable + """
import json, os, sys
token = os.environ['SYNTHETICS_GATEWAY_BEARER']
assert token not in sys.stdin.read()
assert token not in ' '.join(sys.argv)
assert any(s.startswith('shell_environment_policy.exclude=') and 'SYNTHETICS_GATEWAY_BEARER' in s for s in sys.argv)
print(token, file=sys.stderr)
print(json.dumps({'type':'item.completed', 'item':{'type':'agent_message', 'text':'Done ' + token}}))
print(json.dumps({'type':'turn.completed'}))
""")
        runtime.chmod(0o700)
        config = dict(version=1, executor=dict(adapter="codex-cli", executable="./runtime"),
                      connection=dict(protocol="openai-responses", model="default", base_url="https://example.org/v1",
                                      auth=dict(type="bearer-secret", name="bot")))
        path = self.root / "brain.json"
        path.write_text(json.dumps(config))
        return path, config

    def test_gateway_pin_rotation_revocation_and_no_leakage(self):
        from synthetics.brain import BrainError, make_brain
        from synthetics.engine import Engine
        self.create()
        path, config = self.gateway()
        args = ("--brain-config", str(path))
        secrets.put("wrong", NEXT)
        self.assertIn("referencing this credential", self.cli("secret", "grant", "wrong", *args, ok=False))
        self.assertEqual(secrets.access(self.home), [])
        brain = make_brain(self.home, brain_config=path)
        self.assertNotIn("bot", json.dumps(brain.capabilities))
        with patch.dict(os.environ, SYNTHETICS_GATEWAY_BEARER="no-fallback"):
            with self.assertRaises(BrainError):
                brain.delegate._environment("run-test", self.root)
        grant = self.cli("secret", "grant", "bot", *args)
        self.assertEqual(brain.delegate._environment("run-test", self.root)["SYNTHETICS_GATEWAY_BEARER"], VALUE)
        secrets.put("bot", NEXT, rotate=True)
        self.assertEqual(brain.delegate._environment("run-test", self.root)["SYNTHETICS_GATEWAY_BEARER"], NEXT)
        with Store(self.home) as store:
            store.feed("owner", "Start work")
        Engine(self.home, brain).run()
        with Store(self.home) as store:
            self.assertEqual(store.run_list()[0]["status"], "finished")
            self.assertIn("Done [credential redacted]", json.dumps(store.run_list()))
        for file in self.home.rglob("*"):
            if file.is_file():
                for value in (VALUE, NEXT):
                    self.assertNotIn(value.encode(), file.read_bytes(), file.name)
        config["connection"]["base_url"] = "https://changed.example.org"
        path.write_text(json.dumps(config))
        redirected = make_brain(self.home, brain_config=path)
        with self.assertRaises(BrainError):
            redirected.delegate._environment("run-test", self.root)
        self.cli("secret", "revoke", grant["id"])
        with self.assertRaises(BrainError):
            brain.delegate._environment("run-test", self.root)

    def test_gateway_rejects_non_ascii_and_whitespace_in_managed_tokens(self):
        from synthetics.brain import BrainError, make_brain
        self.create()
        path, _ = self.gateway()
        self.cli("secret", "grant", "bot", "--brain-config", str(path))
        brain = make_brain(self.home, brain_config=path)
        for invalid in (VALUE + " space", VALUE + "é"):
            secrets.put("bot", invalid, rotate=True)
            with self.assertRaisesRegex(BrainError, "bearer token is invalid") as error:
                brain.delegate._environment("run-test", self.root)
            self.assertNotIn(VALUE, str(error.exception))

    def test_gateway_reference_schema_is_strict_and_public_errors_hide_values(self):
        from synthetics import brainconfig
        path, config = self.gateway()
        for auth in ({"type": "bearer-secret", "name": VALUE},
                     {"type": "bearer-secret", "name": "bot", "variable": "OVERRIDE"},
                     {"type": "bearer-secret", "name": "bot", "scope": "override"},
                     {"type": "bearer-secret", "token": VALUE}):
            config["connection"]["auth"] = auth
            path.write_text(json.dumps(config))
            with self.assertRaises(brainconfig.BrainConfigError) as error:
                brainconfig.load(path)
            self.assertNotIn(VALUE, str(error.exception))
