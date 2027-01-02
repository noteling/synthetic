"""`worker restart` after an update with another Python: no success while the old version would keep running."""
import json
import plistlib
import shlex
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from synthetics import desk_fix, install, service
from synthetics.store import Store

CONNECTION = "com.synthetics.adapter.postern-a"


class OtherPython(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.home, self.agents, self.user = self.root / "my ada", self.root / "agents", self.root / "user"
        with Store(self.home) as store:
            self.label = install.worker_label(store.initialize("Ada", "Research", "test"))
        # The new version, as pip installs it, is where this command runs from.
        self.new = self.package(self.root / "new", "new")
        info = self.new / "synthetics-9.dist-info"
        info.mkdir()
        (info / "direct_url.json").write_text(json.dumps(
            dict(url="https://example.test/s", vcs_info=dict(vcs="git", commit_id="abc", requested_revision="v9"))))
        self.calls = []
        self.state = "running"
        for target, name, value in (
                (service, "_agents_directory", lambda value: Path(value or self.agents)),
                (service, "_launchctl", lambda args: self.calls.append(args[-1].rsplit("/", 1)[-1])),
                (service, "request_restart", lambda label, wait_seconds=10.0: self.calls.append(label)),
                (desk_fix, "_adapter_job", lambda label, asked=None: (self.state, 1)),
                (desk_fix, "_adapter_up", lambda *args, **kwargs: True),
                (install, "ROOT", self.new),
                (install.Path, "home", staticmethod(lambda: self.user))):
            mock = patch.object(target, name, value)
            mock.start()
            self.addCleanup(mock.stop)

    def package(self, folder, text):
        (folder / "synthetics/prompts").mkdir(parents=True)
        (folder / "synthetics/engine.py").write_text(text)
        (folder / "synthetics/prompts/a.md").write_text("same")
        return folder

    def job(self, label, folder, python=sys.executable):
        """A plist as `worker install` and `setup` write it, run from the Synthetics in ``folder``."""
        argv = [python, "-u", "-m", "synthetics", "--home", str(self.home), "serve"]
        if label == CONNECTION:
            config = self.root / "postern.json"
            config.write_text(json.dumps(dict(v=1, key_file="k", homes=[str(self.home)], inbox="i", outbox="o")))
            argv = [python, "-m", "synthetics", "postern", "run", "--config", str(config)]
        with patch.object(install, "ROOT", folder):
            path = (install.write_adapter if label == CONNECTION else install.write_worker)(self.home, label, argv)
        self.assertEqual(plistlib.loads(path.read_bytes())["EnvironmentVariables"]["PYTHONPATH"], str(folder))

    def restart(self, command="restart"):
        return install.handle(SimpleNamespace(command="worker", worker_command=command, label=None,
                                              launch_agents_dir=None, never_loaded=False), self.home)

    def refused(self):
        with self.assertRaises(RuntimeError) as caught:
            self.restart()
        self.assertEqual(self.calls, [])
        self.assertIn("Ada was not restarted", str(caught.exception))
        return str(caught.exception)

    def test_old_version_elsewhere_is_refused_with_the_command_that_fixes_it(self):
        self.job(self.label, self.package(self.root / "venv/lib", "old"))
        said = self.refused()
        self.assertIn("uses the Python %s, with the Synthetics in %s/venv/lib" % (sys.executable, self.root), said)
        self.assertEqual(shlex.split(said.split("\n\n")[1]), [
            sys.executable, "-m", "pip", "install", "--force-reinstall", "git+https://example.test/s@abc", "&&",
            sys.executable, "-m", "synthetics", "--home", str(self.home), "worker", "restart"])

    def test_a_copy_in_the_users_own_folder_is_replaced_with_user(self):
        for n, base in enumerate(("Library/Python/3.9/lib/python/site-packages", ".local/lib/python3.9/site-packages")):
            with self.subTest(base):
                self.job(self.label, self.package(self.user / base, "old"))
                self.assertIn(" -m pip install --user --force-reinstall ", self.refused())

    def test_the_same_version_elsewhere_restarts(self):
        other = self.package(self.root / "other", "new")
        (other / "synthetics/__pycache__").mkdir()
        (other / "synthetics/__pycache__/engine.pyc").write_text("x")
        self.job(self.label, other)
        self.job(CONNECTION, other)
        self.assertTrue(self.restart()["restart_requested"])
        self.assertEqual(self.calls, [self.label, CONNECTION])

    def test_a_file_only_one_version_has_counts(self):
        old = self.package(self.root / "old", "new")
        (self.new / "synthetics/added.py").write_text("")
        self.job(self.label, old)
        self.refused()

    def test_a_file_that_pip_does_not_install_does_not_count(self):
        (self.new / "synthetics/.DS_Store").write_text("")  # this command runs from a clone that Finder looked into
        self.job(self.label, self.package(self.root / "other", "new"))
        self.restart()
        self.assertEqual(self.calls, [self.label])

    def test_a_module_left_over_from_an_older_version_does_not_count(self):
        other = self.package(self.root / "other", "new")
        (other / "synthetics/deleted.py").write_text("")  # pip can install it again from a clone's build/lib
        self.job(self.label, other)
        self.restart()
        self.assertEqual(self.calls, [self.label])

    def test_an_old_prompt_counts(self):
        old = self.package(self.root / "old", "new")
        (old / "synthetics/prompts/a.md").write_text("old")
        self.job(self.label, old)
        self.refused()

    def test_an_old_connection_is_refused_before_anything_restarts(self):
        self.job(self.label, self.new)
        self.job(CONNECTION, self.package(self.root / "old", "old"))
        self.assertIn(str(self.root / "old"), self.refused())
        self.state = "stopped"  # it stays stopped, so it doesn't matter here
        self.restart()
        self.assertEqual(self.calls, [self.label])

    def test_source_folder(self):
        old = self.package(self.root / "my old", "old")
        (old / "pyproject.toml").write_text("")
        self.job(self.label, old)
        said = self.refused()
        self.assertNotIn("pip install", said)
        self.assertEqual(shlex.split(said.split("\n\n")[1])[:3], ["PYTHONPATH=%s" % old, sys.executable, "-m"])

    def test_no_command_when_pip_left_no_source(self):
        shutil.rmtree(self.new / "synthetics-9.dist-info")
        self.job(self.label, self.package(self.root / "old", "old"))
        said = self.refused()
        self.assertIn("Install the new version with that Python too, then run:", said)
        self.assertNotIn("pip install", said)

    def test_a_python_that_is_gone(self):
        gone = str(self.root / "gone/python3")
        for folder in (self.package(self.root / "old", "old"), self.new):  # also without an update: launchctl would hang
            self.job(self.label, folder, python=gone)
            said = self.refused()
            self.assertIn("the Python it uses is no longer on this Mac: %s. Install that Python again" % gone, said)
            self.assertNotIn("pip install", said)

    def test_stop_and_start_still_work(self):
        self.job(self.label, self.package(self.root / "old", "old"))
        for command in ("stop", "start"):
            self.restart(command)
        self.assertEqual(self.calls, [self.label, self.label + ".plist"])  # start loads the installed file again


if __name__ == "__main__":
    unittest.main()
