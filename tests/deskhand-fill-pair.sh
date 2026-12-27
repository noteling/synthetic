#!/bin/sh
# Offline: compile the actual pair helper against recording doubles only.
set -eu
umask 077
dir=$(mktemp -d)
trap 'rm -rf "$dir"' EXIT
src=helpers/deskhand4/Deskhand.swift
echo "$PWD/$src"
grep -F 'guard post(source, tap: tap, key: 0, flags: .maskCommand)' "$src" >/dev/null
cat > "$dir/main.swift" <<'SWIFT'
import Darwin
typealias CGEventSource = Int
typealias CGEventTapLocation = Int
struct CGEventFlags: OptionSet {
    let rawValue: Int
    static let maskCommand = Self(rawValue: 1)
}
var trace = [String]()
var failUp = false
var requestStop = false
var stopped = false
func timedSleep(_ micros: Int) {
    // Simulate a pending refusal during the gap. No exit inside a pair.
    if requestStop && !stopped {
        trace.append("stop requested")
        stopped = true
    }
}
final class CGEvent {
    var flags = CGEventFlags(rawValue: 2) // inherited state must be overwritten
    let name: String
    init?(keyboardEventSource: Int?, virtualKey: UInt16, keyDown: Bool) {
        if !keyDown && failUp { return nil }
        name = "\(virtualKey) " + (keyDown ? "down" : "up")
    }
    func keyboardSetUnicodeString(stringLength: Int, unicodeString: [UInt16]) {}
    func post(tap: Int) { trace.append("\(name) \(flags.rawValue)") }
}
SWIFT
sed -n '/^func post(_ source:/,/^}/p' "$src" >> "$dir/main.swift"
cat >> "$dir/main.swift" <<'SWIFT'
var failed = false
for mode in ["stop", "normal", "allocation failure"] {
    trace = []
    stopped = false
    failUp = mode == "allocation failure"
    requestStop = mode == "stop"
    let ok = post(nil, tap: 1, key: 0, flags: .maskCommand)
    if stopped { trace.append("refused") }
    print(mode, trace)
    let expected = failUp ? [] : requestStop ?
        ["0 down 1", "stop requested", "0 up 0", "refused"] : ["0 down 1", "0 up 0"]
    if trace != expected || ok == failUp { failed = true }
}
if failed { exit(1) }
SWIFT
swiftc -swift-version 5 "$dir/main.swift" -o "$dir/check"
"$dir/check"
