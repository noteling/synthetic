"""Check the default Apple Development DR before self-test; never replace a pin."""
from pathlib import Path
import re
import subprocess
import sys

CODESIGN = "/usr/bin/codesign"
IDENTIFIER = 'identifier "local.synthetics.deskhand4"'
ISSUER = "certificate 1[field.1.2.840.113635.100.6.2.1] /* exists */"
NAME = r"Apple Development: (?!\s)[^()\x00-\x1f\x7f\"\\]+(?<!\s) \([A-Z0-9]{10}\)"


def validate(dr, identity):
    leaf = f'certificate leaf[subject.CN] = "{identity}"'
    # Only accept a known conjunction. Unknown Apple formatting requires review,
    # not falling back to matching a few substrings in a broader expression.
    parts = dr.split(" and ")
    if ("cdhash" in dr.lower() or len(parts) != 4 or IDENTIFIER not in parts
            or "anchor apple generic" not in parts or ISSUER not in parts
            or leaf not in parts):
        raise SystemExit("unexpected Deskhand Apple Development requirement")


def check(identity, app, saved=None):
    result = subprocess.run([CODESIGN, "-dr-", app], check=True, text=True,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    print(result.stdout, end="", flush=True)
    lines = result.stdout.splitlines()
    if len(lines) != 2 or not lines[0].startswith("Executable=") or not lines[1].startswith("designated => "):
        raise SystemExit("expected one designated requirement")
    dr = lines[1][len("designated => "):]
    validate(dr, identity)
    expected = dr if saved is None else Path(saved).read_text().removesuffix("\n")
    validate(expected, identity)
    subprocess.run([CODESIGN, "--verify", "--strict", "-R", "=" + expected, app], check=True)
    if saved is None:
        with (Path(app).parent / "first.dr").open("x") as pin:
            pin.write(dr + "\n")


if __name__ == "__main__":
    name = sys.argv[1]
    if not re.fullmatch(NAME, name):
        raise SystemExit("expected full Apple Development identity")
    if len(sys.argv) > 2:
        check(*sys.argv[1:])
