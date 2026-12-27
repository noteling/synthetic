#!/bin/sh
set -eu
umask 077
s=helpers/deskhand4/Deskhand.swift
pwd; shasum -a 256 "$s"
d=$(mktemp -d "$PWD/.record.XXXXXXXX")
trap 'rm -rf "$d"' EXIT
grep -q '^final class SpawnRecord' "$s" || { echo 'FAIL no durable record before wait'; exit 1; }
{
echo 'import Foundation'
sed -n '/^\/\/ BEGIN spawn record/,/^\/\/ END spawn record/p' "$s"
echo 'var synced = false
func fsync(_ fd: Int32) -> Int32 {
    synced = true
    return Darwin.fsync(fd)
}
class Fake {
    var sample: SpawnIdentity
    let record: SpawnRecord
    init(_ a: SpawnIdentity, _ r: SpawnRecord) { sample = a; record = r }
    func identity() -> SpawnIdentity? { sample }
    func spawn() -> Bool { true }
    let output = 1
    func read(_ f: Int, _ b: inout UInt8, _ n: Int) -> Int { errno = EAGAIN; return -1 }'
sed -n '/^    private func recordedSpawn()/,/^    }/p; /^    func pending()/,/^    }/p' "$s" | sed 's/private func recordedSpawn/func recordedSpawn/'
echo '}'
cat <<'SWIFT'
func check(_ b: Bool, _ why: String) {
    if !b { print("FAIL",why); exit(1) }
}
let root = CommandLine.arguments[1]
let dir = root + "/jobs/job-" + String(repeating:"a",count:32)
try FileManager.default.createDirectory(atPath:dir,withIntermediateDirectories:true)
let file = dir + "/viewer-spawn.jsonl"
let r = SpawnRecord(dir)
let a = SpawnIdentity(pid:42, sec:1700000000, usec:123456, executable:"/fake", dev:7, ino:12345678901234567)
let host = Fake(a,r)
check(!host.pending(), "missing")
check(r.prepare(), "prepare")
check(!r.matches(a), "empty")
check(host.recordedSpawn(), "append")
check(synced, "sync")
check(host.pending(), "positive")
check(r.matches(a), "readback")
check(!r.append(a) && !SpawnRecord(dir).prepare(), "exclusive")
let bytes = try Data(contentsOf: URL(fileURLWithPath:file))
let json = try JSONSerialization.jsonObject(with:bytes) as! [String:Any]
check(json["lstartUTC"] as? String == "2023-11-14T22:13:20.123456Z", "time")
for key in ["pid","sec","usec","executable","dev","ino"] {
    var b = a
    switch key {
    case "pid": b.pid += 1
    case "sec": b.sec += 1
    case "usec": b.usec += 1
    case "executable": b.executable += "2"
    case "dev": b.dev += 1
    default: b.ino += 1
    }
    host.sample = b
    check(!host.pending(), key)
}
let copy = try Data(contentsOf:URL(fileURLWithPath:file))
check(bytes == copy, "untouched")
host.sample = a
let extra = try FileHandle(forWritingTo:URL(fileURLWithPath:file))
extra.write(Data([32]))
extra.closeFile()
check(!host.pending(), "changed bytes")
check(unlink(file)==0 && !host.pending(), "removed")
try bytes.write(to:URL(fileURLWithPath:file))
check(!r.matches(a), "replacement")
print("END")
SWIFT
} >"$d/test.swift"
swift "$d/test.swift" "$d"
