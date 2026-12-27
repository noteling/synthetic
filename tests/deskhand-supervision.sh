#!/bin/sh
set -eu
src=helpers/deskhand4/Deskhand.swift
echo "$PWD/$src"; shasum -a 256 "$src"
grep -q '^// BEGIN viewer supervision' "$src" || { echo 'FAIL no owned launch path'; exit 1; }
{
echo 'import AppKit
import Security
import CryptoKit
func timedSleep(_ n: UInt32) { exit(2) }'
sed -n '/^\/\/ BEGIN viewer supervision/,/^\/\/ END viewer supervision/p' "$src"
grep -q 'class OpenTrace' "$src" || { echo 'print("FAIL missing opening diagnostics"); exit(1)'; exit; }
cat <<'SWIFT'
func check(_ b: Bool, _ why: String) {
    if !b { print("FAIL", why); exit(1) }
}
for fault in ["", "idle", "existing", "marker", "seal", "race", "lateIdle", "spawn", "dead", "signature", "lateSeal", "challenge"] {
    var trace = ""
    let report = OpenTrace()
    let ok = launchViewer(report: report, quiet: {
        trace += "q"; return fault != "idle" && !(fault == "lateIdle" && trace.contains("m"))
    }, absent: {
        let race = trace.contains("a"); trace += "a"; return fault != "existing" && !(fault == "race" && race)
    }, reserve: { trace += "m"; return fault != "marker" },
    sealed: { trace += "s"; return fault != "seal" && !(fault == "lateSeal" && trace.contains("p")) },
    spawn: { trace += "p"; return fault != "spawn" },
    live: { trace += "l"; return fault != "dead" },
    signed: { trace += "v"; return fault != "signature" },
    send: { trace += "c"; return fault != "challenge" })
    check(ok == fault.isEmpty, fault)
    let expected = ["race":"existing","lateIdle":"idle","lateSeal":"seal"][fault] ?? fault
    check((report.first?.rawValue ?? "") == expected, "launch " + fault)
    if !ok {
        _ = report.check(false, .minimized)
        check(report.first?.rawValue == expected, "first")
    }
    if ["idle","existing","seal"].contains(fault) { check(!trace.contains("m"), "early " + fault) }
    if fault == "idle" { check(trace == "q", "initial") }
    check(trace.contains("p") == ["","spawn","dead","signature","lateSeal","challenge"].contains(fault), "spawn " + fault)
    check(trace.contains("c") == ["","challenge"].contains(fault), "challenge " + fault)
}
SWIFT
grep -q recheckActive "$src" || { echo 'print("FAIL unsplit front"); exit(1)'; exit; }
cat <<'SWIFT'
for fault in ["","extra","path","bundle","pid","relaunch","exit","recheckActive","live","signature","idle","marker"] {
    let report = OpenTrace()
    let ok = viewerBound(report: report, count: fault == "extra" ? 2 : 1, path: fault != "path",
        bundle: fault != "bundle", pid: fault != "pid", same: fault != "relaunch",
        running: fault != "exit", front: report.check(fault != "recheckActive", .recheckActive), live: { fault != "live" },
        signed: { fault != "signature" }, quiet: { fault != "idle" }, reserved: { fault != "marker" })
    check(ok == fault.isEmpty, "bound " + fault)
    check((report.first?.rawValue ?? "") == fault, "current " + fault)
}
final class Current {
    struct NSRunningApplication: Equatable {
        var executableURL: URL?, bundleURL: URL?, bundleIdentifier: String?
        var processIdentifier: pid_t = 1, isTerminated = false, isActive = false
    }
    struct Front { func same() -> Bool? { true } }
    let front = Front(), report = OpenTrace(), pid: pid_t = 1
    let viewerBin = "", viewerPath = "", viewerID = ""
    let alive: Bool
    init(_ alive: Bool) { self.alive = alive }
    func apps() -> [NSRunningApplication] { [] }
    func live() -> Bool { alive }
    func signed() -> Bool { true }
    func reserved() -> Bool { true }
SWIFT
sed -n '/^    func current(_ owner:/,/^    }$/p' "$src"
cat <<'SWIFT'
}
for alive in [true,false] {
    let c = Current(alive)
    check(c.current(nil, { true }) == nil && c.report.first?.rawValue == (alive ? "missing" : "dead"), "absent alive=\(alive)")
}
let token = UUID().uuidString
for fault in ["","crash","missing","old","extra","wrong","left","idle","timeout"] {
    let receipt = fault == "missing" ? "" : (fault == "old" ? "closed:" : "pass18:") + token + (fault == "extra" ? "x" : "")
    check(viewerClosed(fault == "timeout" ? nil : fault == "crash" ? 9 : 0,
        Data(receipt.utf8), fault == "wrong" ? UUID().uuidString : token,
        absent: fault != "left", quiet: fault != "idle") == fault.isEmpty, "close " + fault)
}
print("supervision controls passed")
SWIFT
} | swift -
