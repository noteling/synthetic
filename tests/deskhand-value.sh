#!/bin/sh
# Extract the real fill branch. No ApplicationServices, just recording fakes.
set -eu
umask 077
tmp=$(mktemp -d "$PWD/.value.XXXXXXXX")
trap 'rm -rf "$tmp"' EXIT
src=helpers/deskhand4/Deskhand.swift
echo "$PWD/$src"; shasum -a 256 "$src"; swiftc --version
cat > "$tmp/main.swift" <<'SWIFT'
import Foundation
let scenario = CommandLine.arguments[2]
var trace = [String]()
func fail(_ name: String) -> Bool {
    trace.append(name)
    return scenario == name + String(trace.filter { $0 == name }.count)
}
SWIFT
sed -n '/^func ticks()/,/^var typingStart/p
/^enum Exit:/,/^\/\/ MARK: argument/p' "$src" | sed '/var out = fields/a\
    out["trace"] = trace.joined()
s/^let nativeStart = ticks()$/let nativeStart = ticks() - (scenario.hasPrefix("ran") ? 70_000_000_000 : 0)/
' >> "$tmp/main.swift"
cat >> "$tmp/main.swift" <<'SWIFT'
func CFEqual(_ a:Int,_ b:Int) -> Bool { a == b }
let app = 1, bundle = "com.apple.Safari", target = 42
struct Fixture {
    func check(_ point: FixturePoint, _ prior: Int) -> Int {
        precondition(prior == target)
        if fail("T") { refuse(.refused,"fixture_changed") }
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
    if fail("Q") { return 59 }
    return scenario == "io" ? .infinity : ["ran", "ranHID"].contains(scenario) ? 100 : 60
}
struct CGEventType { init?(rawValue:UInt32) {} }
extension NSNumber { var rawValue:UInt64 { uint64Value } }
enum CGEventSource {
    enum State { case hidSystemState, combinedSessionState }
    static func secondsSinceLastEventType(_ state:State,eventType:CGEventType) -> Double {
        precondition(state == .hidSystemState)
        return scenario == "age" ? 59 : scenario == "unknown" ? .nan : ["ran", "ranIO"].contains(scenario) ? 100 : 60
    }
    static func flagsState(_ state:State) -> NSNumber {
        // "hid:<n>", "combined:<n>" or "both:<n>": raw word from that source.
        let part = scenario.split(separator: ":")
        guard part.count == 2, let raw = UInt64(part[1]) else { return 0 }
        let name = state == .hidSystemState ? "hid" : "combined"
        return NSNumber(value: part[0] == name || part[0] == "both" ? raw : 0)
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
python3 -IB - "$tmp/test" <<'PYTEST'
import json, subprocess, sys
trace = 'PTFSRTFQWTFQRTFQ'
failed = False
def check(name, path, cause, code=5):
    global failed
    p = subprocess.run([sys.argv[1],"--fixture-fill",name],capture_output=True)
    r = json.loads(p.stdout)
    failed |= not code and r.get("fields") != [{"method":"AXValue","read_back_ok":True}]
    status = ("verified" if not code else "acted_then_stopped" if "WTFQR" in path and
              cause != "value_mismatch" else "write_uncertain" if "W" in path else "not_attempted")
    if code and "W" in path:
        code = 6
    got = (r.get("trace"),p.returncode,r.get("exit"),r.get("status"),r.get("reason"))
    expected = (path,code,code,status,cause)
    print(name,":",got,"expected",expected)
    failed |= got != expected
check("success",trace,None,0)
# Running for 70 s: input 60 s ago came after the start, input 100 s ago before it.
check("ran",trace,None,0)
for name in ("io","age","unknown","ranIO","ranHID"):
    check(name,trace[:8],"not_idle")
# Only non-coalesced (0x100) and the mark of a synthetic event (0x20000000) are ignored; every other bit refuses, alone or with them.
for source in ("hid","combined","both"):
    for word in (0x100, 0x20000000, 0x20000100):
        check("%s:%d"%(source,word),trace,None,0)
    for bit in range(64):
        if bit not in (8, 29):
            for word in (1<<bit, 1<<bit|0x100, 1<<bit|0x20000000, 1<<bit|0x20000100):
                check("%s:%d"%(source,word),trace[:8],"not_idle")
check("readonly",trace[:4],"not_settable")
check("occupied",trace[:5],"not_empty")
check("wrong",trace[:13],"value_mismatch")
for i,c in enumerate(trace,1):
    name = c + str(trace[:i].count(c))
    why = dict(P="no_post_event",T="fixture_changed",F="focus_moved",S="not_settable",
               R="not_empty" if i<9 else "value_mismatch",Q="not_idle",W="write_uncertain")[c]
    check(name,trace[:i],why,4 if c=="P" else 5)
print("END failed=",failed)
sys.exit(int(failed))
PYTEST
