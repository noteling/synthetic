"""Loading the command line stays cheap: libraries only a few commands need are loaded by those commands."""
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HEAVY = ("asyncio", "urllib.request", "http.client", "ssl")


class CliImports(unittest.TestCase):
    def test_loading_the_command_line_leaves_network_libraries_out(self):
        code = "import sys, synthetics.cli; synthetics.cli.parser(); print(synthetics.cli.__file__); print(*[m for m in %r if m in sys.modules])"
        out = subprocess.run([sys.executable, "-c", code % (HEAVY,)], cwd=str(ROOT), check=True,
                             env={"PYTHONPATH": str(ROOT)}, stdout=subprocess.PIPE, universal_newlines=True).stdout
        where, loaded = out.split("\n")[:2]
        self.assertEqual(Path(where).resolve(), ROOT / "synthetics" / "cli.py")
        self.assertEqual(loaded, "")


if __name__ == "__main__":
    unittest.main()
