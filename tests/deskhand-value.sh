#!/bin/sh
# Extract the real fill branch. No ApplicationServices, just recording fakes.
set -eu
umask 077
tmp=$(mktemp -d "$PWD/.value.XXXXXXXX")
trap 'rm -rf "$tmp"' EXIT
src=helpers/deskhand/Deskhand.swift
echo "$PWD/$src"; shasum -a 256 "$src"; swiftc --version
cat > "$tmp/main.swift" <<'SWIFT'
import Foundation
let scenario = CommandLine.arguments[1]
var trace = [String]()
func fail(_ name: String) -> Bool {
    trace.append(name)
    return scenario == name + String(trace.filter { $0 == name }.count)
}
enum Code { case ok, refused, failed, noPermission }
func refuse(_ code: Code, _ why: String) -> Never { print("stop", trace.joined()); exit(0) }
func emit(_ code: Code, _ fields: [String:Any]) -> Never {
    let data = fields["fields"] as! [[String:Any]]
    precondition(data.count == 1 && data[0].count == 2 && data[0]["method"] as? String == "AXValue"
                 && data[0]["read_back_ok"] as? Bool == true)
    print("ok", trace.joined()); exit(0)
}
func CFEqual(_ a:Int,_ b:Int) -> Bool { a == b }
let app = 1, bundle = "com.apple.Safari", target = 42
struct Fixture {
    func check(_ point: FixturePoint, _ prior: Int) -> Int {
        precondition(prior == target)
        if fail("T") { refuse(.refused,"changed") }
        return target
    }
}
let fixture = Fixture()
struct FillField { let label:String; let role:String; let text:String }
func fill(_ b:String,_ h:String,_ f:[FillField],verify:(Int,FixturePoint)->Void) -> Never {
    print("key path"); exit(0)
}
func CGPreflightPostEventAccess() -> Bool { !fail("P") }
func fillTargetOK(_ b:String,_ a:Int,_ t:Int) -> String? {
    precondition(t == target && a == app && b == bundle)
    return fail("F") ? "focus_moved" : nil
}
func hardwareIdle() -> Double {
    if fail("Q") { return 599 }
    return scenario == "io" ? .infinity : 600
}
struct CGEventType { init?(rawValue:UInt32) {} }
extension NSNumber { var rawValue:UInt64 { uint64Value } }
enum CGEventSource {
    enum State { case hidSystemState, combinedSessionState }
    static func secondsSinceLastEventType(_ state:State,eventType:CGEventType) -> Double {
        precondition(state == .hidSystemState)
        return scenario == "age" ? 599 : scenario == "unknown" ? .nan : 600
    }
    static func flagsState(_ state:State) -> NSNumber {
        if state == .hidSystemState { return scenario == "hid" ? 1 : 0 }
        return scenario == "combined" ? 0x20000000 : 0
    }
}
typealias AXUIElement = Int
let kAXValueAttribute = "AXValue"
enum Status { case success, failure }
func AXUIElementIsAttributeSettable(_ t:Int,_ key:CFString,_ out:inout DarwinBoolean) -> Status {
    precondition(t == target && key as String == "AXValue")
    out = DarwinBoolean(scenario != "readonly")
    return fail("S") ? .failure : .success
}
func AXUIElementSetAttributeValue(_ t:Int,_ key:CFString,_ payload:CFString) -> Status {
    precondition(t == target && key as String == "AXValue" && payload as String == "Cedar")
    return fail("W") ? .failure : .success
}
func str(_ t:Int,_ key:String) -> String? {
    precondition(t == target && key == "AXValue")
    if fail("R") { return nil }
    if trace.contains("W") { return scenario == "wrong" ? "Cedar " : "Cedar" }
    return scenario == "occupied" ? "X" : ""
}
SWIFT
sed -n '/^func valueQuiet(/,/^}/p
/^func valueSettable(/,/^}/p
/^func valueWrite(/,/^}/p
/^func fieldValue(/,/^}/p' "$src" >> "$tmp/main.swift"
sed -n '/^enum FixturePoint {/,/^}/p' "$src" >> "$tmp/main.swift"
sed -n '/^func fixtureStep(/,/^}/p' "$src" | sed '1,/^        emit(.ok, \["revealed"/d' | tail -n +2 | sed '$d' >> "$tmp/main.swift"
swiftc -swift-version 5 "$tmp/main.swift" -o "$tmp/test"
rc=0
check() {
    result=$("$tmp/test" "$1")
    echo "$1: $result expected $2"
    [ "$result" = "$2" ] || rc=1
}
check success 'ok PTFSRTFQWTFQRTFQ'
for name in io age unknown hid combined; do check "$name" 'stop PTFSRTFQ'; done
check readonly 'stop PTFS'
check occupied 'stop PTFSR'
check wrong 'stop PTFSRTFQWTFQR'
for pair in P1:P T1:PT F1:PTF S1:PTFS R1:PTFSR T2:PTFSRT F2:PTFSRTF Q1:PTFSRTFQ W1:PTFSRTFQW T3:PTFSRTFQWT F3:PTFSRTFQWTF Q2:PTFSRTFQWTFQ R2:PTFSRTFQWTFQR T4:PTFSRTFQWTFQRT F4:PTFSRTFQWTFQRTF Q3:PTFSRTFQWTFQRTFQ; do
    check "${pair%:*}" "stop ${pair#*:}"
done
echo END rc=$rc
exit "$rc"
