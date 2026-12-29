#!/bin/sh
set -eu
s=helpers/deskhand4/Deskhand.swift
echo "$PWD/$s"; shasum -a 256 "$s"
for arg in --passive18 --preflight --chrome-try; do
for fault in ok path disk live mismatch; do
  result=$({
    echo 'import Foundation'
    sed -n '/^private let parentID =/p; /^private let parentPath =/p' "$s"
    cat <<SWIFT
let fault = "$fault"
let args = "$arg" == "--passive18" ? ["--passive18", "digest", "fake-job"] : "$arg" == "--chrome-try" ? ["--chrome-try", "probe"] : ["--preflight", "--passive18"]
let command = args[0]
enum Code { case usage, refused }
func refuse(_ code: Code, _ reason: String) -> Never {print("stop"); exit(0)}
enum watchdog { static var mode = ""; static func start(_ m: String) {mode = m} }
func runViewer(_ x: String, _ job: String = "") {print(job == "fake-job" ? "go" : "stop")}
func runChrome(_ x: [String]) {print(x == ["probe"] && watchdog.mode == "probe" ? "go" : "stop")}
func preflight() {print("go")}
func verifiedHash(_ path: String, _ id: String, _ pid: Int32) -> Data? {
    guard id == "local.synthetics.deskhand4", fault != "path" else {return nil}
    if pid == 0 { return path == parentPath && fault != "disk" ? Data([1]) : nil }
    guard pid == getpid(), path == parentPath + "/Contents/MacOS/Deskhand", fault != "live" else {return nil}
    return Data([fault == "mismatch" ? 2 : 1])
}
SWIFT
    sed -n '/^private func parentVerified()/,/^}/p; /^switch command {$/,/^case "--fill", "--type"/{ /^case "--fill", "--type"/!p; }' "$s" | tail -n +1
    sed -n '/^case "--preflight":/,/^case "--selftest":/{ /^case "--selftest":/!p; }' "$s"
    echo 'default: print("stop") }'
  } | swift -)
  echo "$arg $fault $result"
  if [ "$fault" = ok ]; then test "$result" = go; else test "$result" = stop; fi
done
done
echo END
