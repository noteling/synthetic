#!/bin/sh
# Offline: compile just the real pre-pin path against scripted reads. No AX or actions.
set -eu
cd "$(dirname "$0")/.."
src=helpers/deskhand4/Deskhand.swift
echo "$PWD/$src"
shasum -a 256 "$src"
swiftc --version
umask 077
tmp=$(mktemp -d "$PWD/.acquisition.XXXXXXXX")
trap 'rm -rf "$tmp"' EXIT
cat > "$tmp/main.swift" <<'SWIFT'
import Foundation
typealias AXUIElement = Int
enum Code { case usage, refused }
let scenario = CommandLine.arguments[1]
var reads = 0, waits = 0, fronts = 0
func finish(_ result: String) -> Never {
    print(result, reads, waits, fronts)
    exit(0)
}
func refuse(_ code: Code, _ why: String, _ extra: [String: Any] = [:]) -> Never {
    if why == "fixture_changed" {
        precondition(extra["fixture_input"] as? String == "window" && extra["fixture_point"] as? String == "initial")
    }
    finish(why)
}
func fixtureURL(_ url: String) -> Bool { true }
func requireTrust() {}
func runningApp(_ bundle: String) -> Int { 1 }
func frontWindow(_ bundle: String, _ app: Int) -> Int {
    fronts += 1
    return scenario == "switch" && fronts > 1 ? 2 : 1
}
func CFEqual(_ a: Int, _ b: Int) -> Bool { a == b }
func hardwareIdle() -> Double { scenario == "input" && waits > 0 ? 1 : 600 }
func timedSleep(_ n: UInt32) {
    precondition(n == 500000 && waits < 6)
    waits += 1
}
func topWebArea(_ window: Int) -> Int? {
    reads += 1
    let ready = ["instant": 1, "late": 6, "absent": 7][scenario] ?? 2
    return reads >= ready ? 42 : nil
}
SWIFT
sed -n '/^enum FixturePoint {/,/^}/p' "$src" >> "$tmp/main.swift"
sed -n '/^func fixtureStep(/,/^    let fixture = Fixture(/ { /let fixture = Fixture(/!p; }' "$src" >> "$tmp/main.swift"
cat >> "$tmp/main.swift" <<'SWIFT'
    finish(area == 42 && window == 1 ? "candidate" : "wrong")
}
fixtureStep("fixture", scenario != "fill")
SWIFT
swiftc -swift-version 5 "$tmp/main.swift" -o "$tmp/test"
status=0
check() {
    actual=$("$tmp/test" "$1")
    echo "$1: $actual (expected $2)"
    [ "$actual" = "$2" ] || status=1
}
check instant 'candidate 1 0 1'
check delayed 'candidate 2 1 2'
check late 'candidate 6 5 6'
check absent 'no_page 6 5 6'
check switch 'fixture_changed 1 1 2'
check input 'not_idle 1 1 1'
check fill 'no_page 1 0 1'
exit "$status"
