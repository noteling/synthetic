#!/bin/sh
# Offline: scripted AX nil at check entry vs acquisition exhaustion.
set -eu
cd "$(dirname "$0")/.."
src=helpers/deskhand4/Deskhand.swift
echo "$PWD/$src"
shasum -a 256 "$src"
umask 077
tmp=$(mktemp -d "$PWD/.phases.XXXXXXXX")
trap 'rm -rf "$tmp"' EXIT
cat > "$tmp/main.swift" <<'SWIFT'
import Foundation
typealias AXUIElement = Int
enum Code { case usage, refused }
let scenario = CommandLine.arguments[1]
var reads = 0
func refuse(_ code: Code, _ why: String, _ extra: [String: Any] = [:]) -> Never {
    precondition(code == .refused && reads == (scenario == "exhausted" ? 6 : 1))
    var report = extra
    report["exit"] = 5
    report["reason"] = why
    print(String(data: try! JSONSerialization.data(withJSONObject: report), encoding: .utf8)!)
    exit(0)
}
func fixtureURL(_ url: String) -> Bool { true }
func requireTrust() {}
func runningApp(_ bundle: String) -> Int { 1 }
let app = 1
func frontWindow(_ bundle: String, _ app: Int) -> Int { 1 }
func CFEqual(_ a: Int, _ b: Int) -> Bool { a == b }
func hardwareIdle() -> Double { 600 }
func timedSleep(_ n: UInt32) { precondition(reads < 6) }
func topWebArea(_ window: Int) -> Int? { reads += 1; return nil }
SWIFT
sed -n '/^enum FixturePoint {/,/^}/p
/^    func check(_ point: FixturePoint/,/guard let hit = try/ { /guard let hit = try/!p; }' "$src" >> "$tmp/main.swift"
echo '    fatalError() }' >> "$tmp/main.swift"
sed -n '/^func fixtureStep(/,/^    let fixture = Fixture(/ { /let fixture = Fixture(/!p; }' "$src" >> "$tmp/main.swift"
cat >> "$tmp/main.swift" <<'SWIFT'
    fatalError()
}
if scenario == "exhausted" { fixtureStep("fixture", true) }
_ = check(["initial": FixturePoint.initial, "before_press": .beforePress, "after_press": .afterPress][scenario]!)
SWIFT
swiftc -swift-version 5 "$tmp/main.swift" -o "$tmp/test"
"${1:-python3}" -B - "$tmp/test" <<'PY'
import json, subprocess, sys
from tests.test_deskhand_trial import Trial, t
print(sys.executable, sys.version, t.__file__)
failed = []
for point in ("initial", "before_press", "after_press", "exhausted"):
    case = Trial()
    case.setUp()
    try:
        case.bad = "--fixture-click"
        case.failure = json.loads(subprocess.check_output([sys.argv[1], point]))
        row = case.trial()[-1]
        print(point, row)
        expected = ("no_page", None, None) if point == "exhausted" else (
            "fixture_changed", "missing_web_area", point)
        if (tuple(row.get(k) for k in ("reason", "fixture_input", "fixture_point")) != expected
                or (row["result"], row["stage"], row["exit"]) != ("stopped", "perform", 5)
                or case.calls != ["--preflight", "--fixture-click"]):
            failed.append(point)
    finally:
        case.doCleanups()
if failed:
    sys.exit("failed: " + ", ".join(failed))
PY
