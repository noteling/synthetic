#!/bin/sh
# Extract actual spawn and lifetime code with a non-GUI, fake blocking main.
set -eu
umask 077
d=$(mktemp -d "$PWD/.life.XXXXXXXX")
trap 'rm -rf "$d"' EXIT
p=helpers/deskhand/Deskhand.swift
v=helpers/deskhand/AgendaViewer.swift
echo "$PWD"; shasum -a 256 "$p" "$v"
grep -q 'guard lifetimeOpen(3)' "$v" || { echo 'FAIL no lifetime gate before GUI'; exit 1; }
{
echo 'import Foundation'
sed -n '/^\/\/ BEGIN lifetime/,/^\/\/ END lifetime/p' "$v"
sed -n '/^let parent = getppid()/,/^guard CommandLine/{ /^guard lifetimeOpen/p; /^watchLifetime/p; }' "$v" | sed 's/seconds: 20/seconds: 2/'
cat <<'SWIFT'
var byte: UInt8 = 0
guard read(0,&byte,1) == 1, read(0,&byte,1) == 0, lifetimeOpen(3) else { _exit(2) }
guard write(1,&byte,1) == 1 else { _exit(2) }
if byte == 1 { usleep(150000); exit(0) }
sleep(6)
exit(5)
SWIFT
} >"$d/child.swift"
swiftc -swift-version 5 "$d/child.swift" -o "$d/child"
{
echo 'import Foundation
let viewerBin = CommandLine.arguments[1]
class Host {
var pid:Int32 = -1, input:Int32 = -1, output:Int32 = -1, lifetime:Int32 = -1'
sed -n '/^    private func spawn()/,/^    }/p' "$p" | sed 's/private func spawn/func spawn/'
cat <<'SWIFT'
}
func check(_ b: Bool, _ name: String) {
    if !b { print("FAIL", name); exit(1) }
}
for mode in ["normal","lost","beforeChallenge","blocked","unexpected"] {
    let h = Host()
    check(h.spawn(), mode)
    var b: UInt8 = mode == "normal" ? 1 : 2
    if mode != "beforeChallenge" {
        check(write(h.input,&b,1)==1 && close(h.input)==0, "challenge")
        for _ in 0..<150 {
            if read(h.output,&b,1)==1 { b = 0; break }
            usleep(10000)
        }
        check(b == 0, "ready "+mode)
    }
    let start = DispatchTime.now().uptimeNanoseconds
    if mode == "lost" || mode == "beforeChallenge" { check(close(h.lifetime)==0,"loss") }
    if mode == "unexpected" { check(write(h.lifetime,&b,1)==1,"unexpected") }
    var status:Int32 = -1
    check(waitpid(h.pid,&status,0)==h.pid, "reap")
    let ms = (DispatchTime.now().uptimeNanoseconds-start)/1000000
    print(mode,status,ms)
    check(status == (mode == "normal" ? 0 : 512), mode)
    check(mode == "blocked" ? (ms > 1200 && ms < 3500) : ms < 1200, "deadline "+mode)
}
SWIFT
} >"$d/host.swift"
swiftc -swift-version 5 "$d/host.swift" -o "$d/host"
"$d/host" "$d/child"
echo END
