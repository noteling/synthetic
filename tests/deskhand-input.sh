#!/bin/sh
# Exercise production fill, post and check with simulated event routing, AX and HID.
set -eu
cd "$(dirname "$0")/.."
src=helpers/deskhand4/Deskhand.swift
echo "$PWD/$src"
shasum -a 256 "$src"
umask 077
tmp=$(mktemp -d "$PWD/.input.XXXXXXXX")
trap 'rm -rf "$tmp"' EXIT
cat > "$tmp/main.swift" <<'SWIFT'
import Foundation
typealias AXUIElement = Int
typealias NSRunningApplication = Int
enum Exit { case noPermission, refused, failed, notFound, ok }
enum State { case hidSystemState, privateState }
enum CGEventTapLocation { case cghidEventTap, cgSessionEventTap }
enum CGEventFlags: ExpressibleByArrayLiteral {
    case maskCommand, none
    init(arrayLiteral elements: Int...) { self = .none }
}
let scenario = CommandLine.arguments[1]
var idle = 601.0, events = 0, checks = 0
class CGEventSource {
    var localEventsSuppressionInterval = 0.25
    let state: State
    init?(stateID: State) {
        if scenario == "nil" { return nil }
        state = stateID
    }
}
class CGEvent {
    var flags: CGEventFlags = []
    let source: CGEventSource?
    init?(keyboardEventSource: CGEventSource?, virtualKey: UInt16, keyDown: Bool) {
        source = keyboardEventSource
    }
    func keyboardSetUnicodeString(stringLength: Int, unicodeString: [UInt16]) {}
    func post(tap: CGEventTapLocation) {
        events += 1
        if scenario == "general" {
            precondition(tap == .cghidEventTap && source?.state == .hidSystemState)
            return
        }
        // Model a reset on HID injection. Session/private isolation on the
        // installed OS still needs the single authorized owner trial.
        if tap == .cghidEventTap || source?.state != .privateState { idle = 0 }
        if events == Int(scenario) && source?.localEventsSuppressionInterval == 0 { idle = 0 }
        if scenario == "unavailable" && events == 4 { idle = -1 }
    }
}
func hardwareIdle() -> Double { checks += 1; return idle }
func requireTrust() {}
func CGPreflightPostEventAccess() -> Bool { true }
func runningApp(_ bundle: String) -> Int { 1 }
func readPage(_ b: String, _ app: Int) -> (host: String, secureVisible: Int) { ("127.0.0.1", 0) }
func matches(_ p: Any, _ s: String) -> [Int] { [1] }
let kAXRoleAttribute = "role", kAXValueAttribute = "value", kAXFocusedAttribute = "focus"
typealias CFString = String
let kCFBooleanTrue = true
func AXUIElementSetAttributeValue(_ t: Int, _ s: String, _ b: Bool) {}
func str(_ t: Int, _ s: String) -> String? { s == "role" ? "AXTextField" : "Cedar" }
func timedSleep(_ n: Int) {}
func ticks() -> Int { 0 }
var typingStart: Int?, typingNS = 0
func fillTargetOK(_ b: String, _ app: Int, _ t: Int) -> String? { nil }
func normalizeReadBack(_ s: String) -> String { s }
struct FillField { let label, role, text: String }
func frontWindow(_ b: String, _ app: Int) -> Int { 1 }
func topWebArea(_ w: Int) -> Int? { 1 }
func CFEqual(_ a: Int, _ b: Int) -> Bool { a == b }
let url = "http://127.0.0.1:1234/deskhand/" + String(repeating: "a", count: 32)
enum Result { case success }
func fixtureRead(_ a: Int, _ s: String) -> (Result, Any?) { (.success, url) }
let fixtureVisible = true
func fixtureHit(_ a: Int, _ clicking: Bool, read: Any, visible: Bool) throws -> Int { 1 }
func refuse(_ code: Exit, _ why: String, _ extra: [String: Any] = [:]) -> Never {
    print(scenario, why, extra["fixture_input"] ?? "-", extra["fixture_point"] ?? "-", events, checks)
    exit(0)
}
func emit(_ code: Exit, _ fields: [String: Any]) -> Never {
    print(scenario, "ok", events, checks)
    exit(0)
}
SWIFT
sed -n '/^func post(/,/^}/p
/^func fill(/,/^}/p
/^func fixtureURL(/,/^}/p
/^func fixtureFailure(/,/^}/p
/^enum FixturePoint {/,/^}/p
/^struct Fixture {/,/^}/p' "$src" >> "$tmp/main.swift"
cat >> "$tmp/main.swift" <<'SWIFT'
let fixture = Fixture(url: url, app: 1, window: 1, web: 1, clicking: false)
fill("com.apple.Safari","127.0.0.1",[FillField(label:"Sample note",role:"AXTextField",text:"Cedar")],
     verify: scenario == "general" ? nil : { target, point in _ = fixture.check(point, target) })
SWIFT
swiftc -swift-version 5 "$tmp/main.swift" -o "$tmp/test"
for scenario in own 1 2 5 10 12 unavailable nil general; do "$tmp/test" "$scenario"; done > "$tmp/result"
diff -u - "$tmp/result" <<'EXPECTED'
own ok 12 8
1 fixture_changed hardware_idle after_cmd_a 2 3
2 fixture_changed hardware_idle after_cmd_a 2 3
5 fixture_changed hardware_idle before_key 6 5
10 fixture_changed hardware_idle before_key 10 7
12 fixture_changed hardware_idle readback 12 8
unavailable fixture_changed hardware_idle before_key 4 4
nil event_failed - - 0 0
general ok 12 0
EXPECTED
cat "$tmp/result"
echo END_PASS
