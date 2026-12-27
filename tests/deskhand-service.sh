#!/bin/sh
set -eu
s=helpers/deskhand4/Deskhand.swift
pwd; shasum -a 256 "$s"
{
echo 'import Foundation'
sed -n '/^enum OpenFailure/,/^func launchViewer/{ /^func launchViewer/!p; }' "$s"
# Exercise the same schedules against the unsplit Boolean gate on repin9.
if ! grep -q '^enum TurnSite' "$s"; then
cat <<'SWIFT'
enum TurnSite: String, CaseIterable { case preReserve, preSpawn, settle, firstWindow, confirmWindow }
extension ViewerTurns {
    convenience init(now: @escaping () -> UInt64, main: @escaping () -> Bool,
                     pump: @escaping (UInt64) -> CFRunLoopRunResult?) {
        self.init(now: now, service: { main() && pump($0) == .timedOut })
    }
    func turn(_ report: OpenTrace, _ quiet: () -> Bool, site: TurnSite) -> Bool { turn(report, quiet) }
}
SWIFT
fi
cat <<'SWIFT'
var bad = false
func check(_ ok: Bool, _ label: String) {
    if !ok { print("FAIL", label); bad = true }
}
let ms: UInt64 = 1_000_000
final class Opening {
    let report = OpenTrace()
    let failure: Int
    init(_ failure: Int) { self.failure = failure }
    var t: UInt64 = 0
    var calls = 0
    var windows = 0
    var owners = 0
    lazy var turns = ViewerTurns(now: { [unowned self] in t }, main: { true }, pump: { [unowned self] ns in
        calls += 1
        t += ns
        return calls == failure ? .finished : .timedOut
    })
    var owner: Int?, root: Int?, original: Int?
    var child: Opening { self }
    func quiet() -> Bool { true }
    func window() -> Int? { windows += 1; return 1 }
    func launch(_ q: () -> Bool) -> Bool { true }
    var dies = 0
    func live() -> Bool { dies == 0 || calls < dies }
    func current(_ app: Int?, _ q: () -> Bool) -> Int? { owners += 1; return 1 }
    func AXIsProcessTrusted() -> Bool { true }
    func AXUIElementCreateApplication(_ pid: Int32) -> Int { 1 }
    enum Status { case success }
    func AXUIElementSetMessagingTimeout(_ app: Int, _ duration: Double) -> Status { .success }
SWIFT
sed -n '/^    func start() -> Bool {/,/^    }$/p' "$s" | sed 's/app.processIdentifier/Int32(app)/'
cat <<'SWIFT'
}
for (n, owners, windows, reason) in [(200,0,0,"settleFinished"), (201,1,0,"firstWindowFinished"),
                                     (202,1,1,"confirmWindowFinished"), (0,1,2,"")] {
    let o = Opening(n)
    check(o.start() == (n == 0) && o.owners == owners && o.windows == windows &&
        (o.report.first?.rawValue ?? "") == reason, "start " + reason)
}
for n in [1,3,200] {
    let o = Opening(0)
    o.dies = n
    check(!o.start() && o.calls == n && o.owners == 0 && o.windows == 0 &&
        o.report.first?.rawValue == "dead" && o.turns.vectors.count == n && o.turns.terminal == "dead", "death \(n)")
    check(!o.turns.turn(OpenTrace(), { true }) && o.calls == n, "death poison")
}
for site in TurnSite.allCases {
    for cause in ["Nested","Stopped","Count","Budget","NonMain","Finished","CFStopped","Handled",
                  "Unknown","PreQuiet","Pump","PostQuiet","Combined","Cumulative","idle","boundary"] {
        let r = OpenTrace()
        var t: UInt64 = 0, cost: UInt64 = 0
        var n = 0, q = 0
        var gate: ViewerTurns!
        var testing = false
        func quiet() -> Bool {
            if !testing { return true }
            q += 1
            if cause == (q == 1 ? "PreQuiet" : "PostQuiet") { t += 80*ms+1 }
            if ["Combined","boundary"].contains(cause) { t += 20*ms }
            return !(q == 2 && ["Finished","idle"].contains(cause))
        }
        gate = ViewerTurns(now: { t }, main: { cause != "NonMain" }, pump: { ns in
            if !testing { t += cost; return .timedOut }
            n += 1
            switch cause {
            case "Nested":
                if n == 1 { _ = gate.turn(r, quiet, site: site == .settle ? .preSpawn : .settle) }
                return .timedOut
            case "Finished": t += 100*ms; return .finished
            case "CFStopped","Stopped": return .stopped
            case "Handled": return .handledSource
            case "Unknown": return nil
            case "boundary": t += 40*ms
            case "Combined": t += 40*ms+1
            case "Pump","idle": t += 80*ms+1
            case "Cumulative": t += 10*ms+1
            default: t += ns
            }
            return .timedOut
        })
        if cause == "Count" {
            for _ in 0..<240 { check(gate.turn(r, quiet), "count limit") }
        }
        if cause == "Budget" || cause == "Cumulative" {
            cost = 70*ms
            for _ in 0..<49 { check(gate.turn(r, quiet), "budget setup") }
            cost = cause == "Budget" ? 69*ms : 60*ms
            check(gate.turn(r, quiet), "budget edge")
        }
        testing = true
        if cause == "Stopped" { check(!gate.turn(OpenTrace(), quiet, site: site), "prime"); n = 0 }
        let ok = gate.turn(r, quiet, site: site)
        let label = site.rawValue + cause
        if cause == "boundary" { check(ok && r.first == nil, label); continue }
        _ = r.check(false, .signature)
        check(!ok && r.first?.rawValue == (cause == "idle" ? "idle" : label), label)
        let calls = n
        check(!gate.turn(r, quiet) && n == calls, "poison " + label)
        check(n == (["Stopped","Count","Budget","NonMain"].contains(cause) ? 0 : 1), "pump " + label)
        if cause == "Finished" { check(q == 1, "CF before post") }
    }
}
for early in [true,false] {
    let r = OpenTrace()
    var t: UInt64 = 0
    var calls = 0
    let g = ViewerTurns(now: { t }, main: { true }, pump: { ns in
        calls += 1
        t += early ? ms : ns
        return .timedOut
    })
    func run(_ n: Int) -> Bool { (0..<n).allSatisfy { _ in g.turn(r, { true }) } }
    let complete = run(2) && g.settle(r,{ true }) && run(2+20+1)
    if early {
        check(!complete && calls == 240 && r.first?.rawValue == "settleCount", "early")
    } else {
        check(complete && calls == 225 && t == 2050*ms, "longest")
    }
}
exit(bad ? 1 : 0)
SWIFT
} | swift -swift-version 5 -
echo PASS service
