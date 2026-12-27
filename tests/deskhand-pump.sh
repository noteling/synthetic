#!/bin/sh
set -eu
s=helpers/deskhand4/Deskhand.swift
pwd; shasum -a 256 "$s"
{
echo 'import Foundation'
sed -n '/^enum OpenFailure/,/^func launchViewer/{ /^func launchViewer/!p; }' "$s"
sed -n '/^\/\/ BEGIN agenda policy/,/^\/\/ END agenda policy/p' "$s"
if ! grep -q 'class PumpPhases' "$s"; then
echo 'extension ViewerTurns { var terminal: String { "-" }; var vectors: [[Any]] { [] } }'
fi
cat <<'SWIFT'
var bad = false
func check(_ pass: Bool, _ label: String) {
    if !pass { print("FAIL",label); bad = true }
}
let ms: UInt64 = 1_000_000
final class Fake {
    var t: UInt64 = 0
    var n = 0, q = 0, effects = 0
    let fault: String
    init(_ f: String) { fault = f }
    let report = OpenTrace()
    var child: Fake { self }
    var owner: Int?, original: Int?, root: Int?
    func launch(_ quiet: () -> Bool) -> Bool { true }
    func live() -> Bool { true }
    func current(_ app: Int?, _ quiet: () -> Bool) -> Int? { effects += 1; return 1 }
    func window() -> Int? { effects += 1; return 1 }
    func AXIsProcessTrusted() -> Bool { true }
    func AXUIElementCreateApplication(_ pid: Int32) -> Int { effects += 1; return 1 }
    enum Status { case success }
    func AXUIElementSetMessagingTimeout(_ app: Int, _ duration: Double) -> Status { .success }
    func quiet() -> Bool {
        q += 1
        if n == 1 && q == 2 && fault == "PostQuiet" { t += 81*ms }
        return n != 2 || fault != "idle"
    }
    lazy var turns: ViewerTurns = ViewerTurns(now: { [unowned self] in t }, pump: { [unowned self] ns in
        n += 1
        t += n == 1 ? 80*ms+1 : n == 3 ? 100*ms : ns
        if n == 2 && fault == "Nested" { check(!turns.allowEntry(report), "nested entry") }
        return n == 2 && fault == "Finished" ? .finished : .timedOut
    })
SWIFT
sed -n '/^    func start() -> Bool {/,/^    }$/p' "$s" | sed 's/app.processIdentifier/Int32(app)/'
cat <<'SWIFT'
}
for (cause,n) in [("window",184),("idle",2),("PostQuiet",1),("Finished",2),("Nested",2)] {
    let o = Fake(cause)
    let r = agendaTrial(start:o.start, observe:{ () -> AgendaFrame<Int>? in o.effects += 1; return nil },
        quiet:{true}, write:{_ in o.effects += 1; return true}, close:{_ in o.effects += 1; return true}, pause:{o.effects += 1})
    check(r.stage == "open" && r.setter == "untouched" && o.effects == 0, "effects "+cause)
    if cause == "idle" { check(o.q == 4, "post idle") }
    check(o.n == n && o.report.first?.rawValue == "settlePump", "count "+cause)
    check(o.turns.terminal == cause && o.turns.vectors.count == n, "terminal "+cause)
    if cause == "window" {
        let debit = o.turns.vectors.last?[9] as? UInt64; check(o.t == 2000000001 && debit == 1499999999, "debit")
    }
    check(!o.turns.allowEntry(o.report) && !o.turns.turn(o.report,{true}) &&
          !o.turns.settle(o.report,{true}) && o.n == n, "permanent "+cause)
}
for fault in ["Count","Budget","NonMain","Clock","Combined","PreQuiet","PostQuiet"] {
    var t: UInt64 = 0, n = 0, q = 0
    var setup = true
    let r = OpenTrace()
    let g = ViewerTurns(now:{t}, main:{fault != "NonMain" || n == 0}, pump:{ ns in
        if setup { t += 71000000; return .timedOut }
        n += 1
        if n == 1 { t += 88000000 }
        else if fault == "Clock" { t -= 1 }
        else if fault != "Count" { t += ns }
        return .timedOut
    })
    if fault == "Budget" {
        for _ in 0..<48 { check(g.turn(r,{true}), "setup budget") }
    }
    setup = false
    let ok = g.settle(r,{
        q += 1
        if fault == "Combined" && q == 3 { t += 71000000 }
        if (fault == "PreQuiet" && q == 3) || (fault == "PostQuiet" && q == 4) { t += 81000000 }
        return true
    })
    check(!ok && r.first?.rawValue == "settlePump" && g.terminal == fault, "latched "+fault)
    check(n == (fault == "Count" ? 240 : ["Budget","NonMain"].contains(fault) ? 1 : 2), "halt "+fault)
}
for cost in [80*ms-1,80*ms,80*ms+1] {
    var t: UInt64 = 0
    let r = OpenTrace()
    let g = ViewerTurns(now:{ t }, pump:{ns in t += t == 0 ? cost : ns; return .timedOut})
    check(g.settle(r,{true}) == (cost <= 80*ms) && t >= 2000*ms, "edge "+String(cost))
}
do {
    var t: UInt64 = 0, cost = 70*ms
    let g = ViewerTurns(now:{t}, pump:{_ in t += cost; return .timedOut})
    let r = OpenTrace()
    for _ in 0..<49 { check(g.turn(r,{true}),"setup") }
    cost = 81*ms
    check(!g.settle(r,{true}) && r.first?.rawValue == "settlePump" && g.terminal == "Cumulative", "same turn")
}
SWIFT
if grep -q 'class PumpPhases' "$s"; then
cat <<'SWIFT'
let p = PumpPhases()
p.begin(10)
p.mark(.entry,11); p.mark(.beforeWaiting,12); p.mark(.afterWaiting,20)
p.mark(.entry,21); p.mark(.exit,22); p.mark(.exit,23)
p.end(24)
check(p.nested && p.wait == 8 && p.gap == 8 && p.left == 4 && p.right == 5, "phases")
SWIFT
fi
echo 'exit(bad ? 1 : 0)'
} | swift -swift-version 5 -
echo PASS pump
