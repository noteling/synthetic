#!/bin/sh
# Deterministic default-path extraction. Never service the real run loop.
set -eu
s=helpers/deskhand4/Deskhand.swift
pwd; shasum -a256 "$s"
umask 077
tmp=$(mktemp -d "$PWD/.spin.XXXXXXXX")
trap 'rm -rf "$tmp"' EXIT
{
echo 'import Foundation'
sed -n '/^enum OpenFailure/,/^func launchViewer/{ /^func launchViewer/!p; }' "$s" |
 sed 's/private let phases/let phases/g;s/CFRunLoopRunInMode(/scripted(/g'
cat <<'SWIFT'
var bad = false
func check(_ ok: Bool, _ label: String) {
    if !ok { bad = true; print("FAIL", fault, label) }
}
var fault = "", t: UInt64 = 0, n = 0, q = 0
var g: ViewerTurns!
let ms: UInt64 = 1_000_000
func scripted(_ mode: CFRunLoopMode, _ seconds: Double, _ once: Bool) -> CFRunLoopRunResult {
    n += 1
    if n == 1 { check(mode == .defaultMode && !once && seconds == (fault == "public" ? 0.01 : 0), "routing") }
    func mark(_ a: CFRunLoopActivity) { g.phases.mark(a,t) }
    if fault != "missing" { mark(.entry) }
    if fault == "nested" { mark(.entry) }
    if fault == "wait" { mark(.beforeWaiting) }
    if fault == "reenter" { _ = g.allowEntry(OpenTrace()) }
    if fault != "cap" { t += ms }
    if fault == "back" { t -= ms+1 }
    if fault == "slow" && n == 1 { t += 79*ms+1 }
    if fault == "exact" || fault == "combined" { t += 79*ms }
    if n % 2 == 0 && fault == "ok" { t += ms }
    if fault != "noexit" { mark(.exit) }
    if fault == "back" { t += 1 }
    if fault == "double" { mark(.entry); mark(.exit) }
    if n % 2 == 1 && fault == "ok" { t += 7*ms }
    switch fault {
    case "finished": return .finished
    case "stopped": return .stopped
    case "handled": return .handledSource
    default: return .timedOut
    }
}
for f in ["public","ok","exact","combined","slow","missing","noexit","double","nested",
          "wait","reenter","back","outside","absent","finished","stopped","handled","cap"] {
    fault = f; t = ms; n = 0; q = 0
    g = ViewerTurns(now: {
        if fault == "outside" && n == 1 { g.phases.mark(.beforeTimers,t) }
        return t
    })
    if f != "absent" { g.install() }
    let r = OpenTrace()
    func quiet() -> Bool { q += 1; if f == "combined" && q == 2 { t += 1 }; return true }
    let ok = f == "public" ? g.turn(r,quiet,site:.settle,ns:10*ms) : g.settle(r,quiet)
    if f == "ok" {
        check(ok && n == 400 && q == 400 && g.vectors.count == 200,"deadline")
        if let a = g.vectors.first {
            check(a[12] as? Int == 2 && a[17] as? Int == 2 && a[18] as? UInt64 == 7*ms &&
                  a[19] as? Int == 6 && a[20] as? Int == 1 && a[9] as? UInt64 == 3490*ms,"gap/debit")
        }
    } else if f == "public" || f == "exact" {
        check(ok && n == (f == "public" ? 1 : 25),"single")
    } else {
        let cause = ["finished":"Finished","stopped":"CFStopped","handled":"Handled","reenter":"Nested",
                     "combined":"Combined","slow":"window","cap":"Unknown","absent":"Unknown"][f] ?? "Trace"
        check(!ok && g.terminal == cause && !g.turn(OpenTrace(),{true}),"sticky "+g.terminal)
        if f == "slow" { check(g.vectors.first?[10] as? Int == 2 && g.vectors.count == 193,"pump") }
        else { check(n == (f == "cap" ? 1000000 : f == "absent" ? 0 : 1),"poll count") }
    }
    _ = g.finish()
}
exit(bad ? 1 : 0)
SWIFT
} > "$tmp/main.swift"
swiftc -swift-version 5 "$tmp/main.swift" -o "$tmp/test"
"$tmp/test"
