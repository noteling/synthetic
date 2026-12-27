"""Check the default Developer ID Application DR before self-test; never replace a pin."""
from pathlib import Path
import re
import subprocess
import sys

CODESIGN = "/usr/bin/codesign"
IDENTIFIER = 'identifier "local.synthetics.deskhand4"'
ISSUER = "certificate 1[field.1.2.840.113635.100.6.2.6] /* exists */"
LEAF = "certificate leaf[field.1.2.840.113635.100.6.1.13] /* exists */"
NAME = r"Developer ID Application: (?!\s)[^()\x00-\x1f\x7f\"\\]+(?<!\s) \([A-Z0-9]{10}\)"


def validate(dr, team):
    ou = "certificate leaf[subject.OU] = "
    parts = dr.split(" and ")
    if (len(parts) != 5 or IDENTIFIER not in parts
            or "anchor apple generic" not in parts or ISSUER not in parts
            or LEAF not in parts
            or (ou + team not in parts and ou + '"' + team + '"' not in parts)):
        raise SystemExit("unexpected Deskhand Developer ID requirement")


def check(team, app, saved=None, *, identity=None):
    result = subprocess.run([CODESIGN, "-dr-", app], check=True, text=True,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    print(result.stdout, end="", flush=True)
    lines = result.stdout.splitlines()
    if len(lines) != 2 or not lines[0].startswith("Executable=") or not lines[1].startswith("designated => "):
        raise SystemExit("expected one designated requirement")
    dr = lines[1][len("designated => "):]
    validate(dr, team)
    expected = dr if saved is None else Path(saved).read_text().removesuffix("\n")
    validate(expected, team)
    subprocess.run([CODESIGN, "--verify", "--strict", "-R", "=" + expected, app], check=True)
    if identity is not None:
        # The default DR binds a team, not a name; reject selector ambiguity too.
        cn = f'certificate leaf[subject.CN] = "{identity}"'
        subprocess.run([CODESIGN, "--verify", "--strict", "-R", "=" + cn, app], check=True)
    if saved is None:
        with (Path(app).parent / "first.dr").open("x") as pin:
            pin.write(dr + "\n")


if __name__ == "__main__":
    name = sys.argv[1]
    if not re.fullmatch(NAME, name):
        raise SystemExit("expected full Developer ID Application identity")
    if len(sys.argv) > 2:
        check(name[-11:-1], *sys.argv[2:], identity=name)
