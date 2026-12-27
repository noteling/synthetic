#!/bin/sh
set -eu
s=helpers/deskhand4/Deskhand.swift
pwd; shasum -a 256 "$s"
{
echo 'import Foundation'
sed -n '/^enum OpenFailure/,/^private let parentID/{ /^private let parentID/!p; }' "$s"
grep -q 'class ViewerTurns' "$s" || echo 'class ViewerTurns { init(service: (UInt64) -> Bool) {} }'
cat <<'SWIFT'
final class Fake {
    let fault: String
    init(_ f: String) { fault = f }
    let report = OpenTrace()
    var samples = 0
    var spawned = false
    var present = false
    lazy var turns = ViewerTurns(pump: { [unowned self] _ in
        samples += 1
        present = (samples == 1 && fault == "early") || (samples == 2 && fault == "late") ||
            (ended && fault == "after")
        if samples == 1 && fault == "reserveFail" { return .finished }
        if samples == 2 && fault == "spawnFail" { return .stopped }
        return ended && fault == "service" ? .finished : .timedOut
    })
    func apps() -> [Int] { present ? [1] : [] }
    func sealed() -> Bool { !(samples == 2 && fault == "seal") }
    func reserved() -> Bool { !(samples == 2 && fault == "marker") }
    func recordedSpawn() -> Bool { spawned = true; return true }
    func live() -> Bool { true }
    func signed() -> Bool { true }
    var record: Fake { self }
    var original: Int? { 1 }
    func matches(_ n: Int) -> Bool { !(ended && samples == 3 && fault == "receipt") }
    var launched: Bool { spawned }
    var ended = false
    var fate = "running"
    let token = UUID().uuidString
    let pid = 10
    let output = 0
    func waitpid(_ p: Int, _ s: inout Int32, _ mode: Int32) -> Int { p }
    func timedSleep(_ n: Int) { exit(4) }
    func read(_ f: Int, _ b: inout [UInt8], _ n: Int) -> Int {
        b = Array(("pass18:" + token).utf8) + [0]; return 43
    }
    func read(_ f: Int, _ b: inout UInt8, _ n: Int) -> Int { 0 }
SWIFT
sed -n '/^    func launch(_ quiet:/,/^    }$/p; /^    func confirm(_ quiet:/,/^    }$/p' "$s" |
    sed '/self.record.prepare()/c\
            return true
    /Darwin.write/c\
            true
    '
cat <<'SWIFT'
}
var bad = false
for fault in ["reserveFail","spawnFail","ok","early","late","marker","seal","receipt","after","service"] {
    let child = Fake(fault)
    let shouldSpawn = ["ok","receipt","after","service"].contains(fault)
    let launched = child.launch({ true })
    if fault == "reserveFail" && child.report.first?.rawValue != "preReserveFinished" { print("FAIL reserve reason"); bad = true }
    if fault == "spawnFail" && child.report.first?.rawValue != "preSpawnCFStopped" { print("FAIL spawn reason"); bad = true }
    let closed = launched && child.confirm({ true })
    if closed && child.fate != "exit:0" { print("FAIL close fate"); bad = true }
    let ok = launched == shouldSpawn && child.spawned == shouldSpawn && closed == (fault == "ok")
    print(ok ? "PASS" : "FAIL", fault)
    if !ok { bad = true }
}
exit(bad ? 1 : 0)
SWIFT
} | swift -swift-version 5 -
