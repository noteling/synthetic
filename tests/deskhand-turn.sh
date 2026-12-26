#!/bin/sh
set -eu
s=helpers/deskhand/Deskhand.swift
pwd; shasum -a 256 "$s"
grep -q 'class ViewerTurns' "$s" || { echo 'FAIL sleep does not service pending observations'; exit 1; }
{
echo 'import Foundation'
sed -n '/^enum OpenFailure/,/^func launchViewer/{ /^func launchViewer/!p; }' "$s"
cat <<'SWIFT'
var bad = false
func check(_ ok: Bool, _ test: String) {
    if !ok { print("FAIL", test); bad = true }
}
for site in [FrontSite.initial, .recheck, .window] {
    for (active, same, suffix) in [(false, nil as Bool?, "Inactive"), (false,true,"Inactive"), (true,nil,"Missing"),
                                   (true,false,"Different"), (true,true,"")] {
        let report = OpenTrace()
        check(site.check(report, active, same) == suffix.isEmpty, "front " + suffix)
        if !suffix.isEmpty {
            _ = report.check(false, .idle)
            check(report.first?.rawValue == String(describing:site) + suffix, "first " + suffix)
        }
    }
}
for fault in ["ok","busy","activity","nested","slow","failed","deadline","count","total","settle"] {
    var t: UInt64 = 0
    var calls = 0
    let r = OpenTrace()
    var gate: ViewerTurns!
    func quiet() -> Bool { fault != "busy" && !(fault == "activity" && calls > 0) && !(fault == "deadline" && t > 0) }
    gate = ViewerTurns(now: { t }, pump: { ns in
        calls += 1
        if fault == "nested" && calls == 1 { _ = gate.turn(r, quiet) }
        t += fault == "slow" ? 200_000_000 : fault == "total" ? 50_000_000 : ns
        return fault != "failed" ? .timedOut : .stopped
    })
    var effect = false
    if fault == "settle" {
        check(gate.settle(r, quiet) && t >= 2_000_000_000 && calls == 200 && t == 2_000_000_000, fault)
        continue
    }
    let n = fault == "count" ? 300 : fault == "total" ? 90 : 1
    if (0..<n).allSatisfy({ _ in gate.turn(r, quiet) }) { effect = true }
    check(effect == (fault == "ok"), fault)
    if fault == "busy" { check(calls == 0, "busy entry") }
    if fault == "nested" { check(calls == 1, "recursion") }
    if !effect { check(!gate.turn(r, { true }), "sticky " + fault) }
}
for old in [true,false] {
    let gate = ViewerTurns()
    let r = OpenTrace()
    final class Cache: @unchecked Sendable { var current = false }
    let cache = Cache()
    cache.current = old
    let timer = Timer(timeInterval: 0, repeats: false) { _ in cache.current = !old }
    RunLoop.main.add(timer, forMode: .common)
    check(gate.turn(r, { true }) && cache.current != old, "common mode")
}
exit(bad ? 1 : 0)
SWIFT
} | swift -swift-version 5 -
echo 'PASS bounded turns and first failure'
