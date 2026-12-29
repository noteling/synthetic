#!/bin/sh
# Test real dispatch without linking any action implementations.
set -eu
umask 077
tmp=$(mktemp -d "$PWD/.block.XXXXXXXX")
trap 'rm -rf "$tmp"' EXIT
src=helpers/deskhand4/Deskhand.swift
{
echo 'import Foundation'
sed -n '/^func ticks()/,/^var typingStart/p
/^enum Exit:/,/^\/\/ MARK: argument/p' "$src"
cat <<'SWIFT'
func parentVerified() -> Bool { fatalError("unexpected parent check") }
enum watchdog { static func start(_ mode:String) { fatalError("unexpected watchdog") } }
func runViewer(_ digest:String,_ job:String) -> Never { fatalError("unexpected viewer") }
func runChrome(_ a:[String]) -> Never { fatalError("unexpected Chrome try") }
func policyFor(_ s:String) -> Int? { 1 }
func isForms(_ s:String) -> Bool { s != "com.apple.calculator" }
func parseFill(_ a:[String]) -> (String,Int)? { ("localhost",1) }
func fill(_ b:String,_ h:String,_ p:Int) -> Never { refuse(.failed,"would_fill") }
func type(_ b:String,_ t:String) -> Never { refuse(.failed,"would_type") }
SWIFT
sed -n '/^let args = Array(CommandLine/,$p' "$src" | sed -E 's/(runAgenda|fixtureStep|capture|preflight|selftest|openApp|read|dump|press|fields)\(.*$/fatalError()/'
} > "$tmp/main.swift"
swiftc -swift-version 5 "$tmp/main.swift" -o "$tmp/test"
python3 -IB - "$tmp/test" <<'PY'
import subprocess, json, sys
failed = False
for args in [["--type","com.apple.calculator","--text","1"]] + [
    ["--fill", b, "--host","localhost","--label","Caller","--role","AXTextField","--text","Ann"]
    for b in ("com.apple.Safari","com.google.Chrome")]:
    p = subprocess.run([sys.argv[1]]+args,capture_output=True)
    r = json.loads(p.stdout)
    print(args[:2],p.returncode,r)
    failed |= (p.returncode,r.get("exit"),r.get("reason")) != (5,5,"typing_disabled")
print("END failed=",failed)
sys.exit(int(failed))
PY
