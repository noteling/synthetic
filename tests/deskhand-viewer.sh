#!/bin/sh
# Only the pure model + handshake parser. Never run the app.
set -eu
v=helpers/deskhand/AgendaViewer.swift
pwd
test -f "$v" || { echo 'FAIL: no private viewer to extract and filter agenda'; exit 1; }
shasum -a 256 "$v"
{
sed '/^\/\/ END offline/d; /^\/\/ BEGIN GUI/,$d' "$v"
cat <<'SWIFT'
func check(_ ok: Bool) { if !ok { print("FAIL model"); exit(1) } }
let maple = "Maple 16:00 UTC ROOM9", cedar = "Cedar 14:30 UTC ROOM7"
let lines = loadAgenda()!
check(lines == [maple, cedar])
check(loadAgenda(agendaBytes + Data([0])) == nil)
for (q, expected) in [("", []), ("Cedar",[cedar]), ("Maple",[maple]), ("NotHere",[]), ("UTC",lines)] {
    check(matches(lines, q) == expected)
}
check(matches(["Cedar alternate"], "Cedar") == ["Cedar alternate"])
let token = UUID().uuidString
for t in ["", "bad", String(repeating:"x",count:36), token+" ", token+"\n", token+token, token] {
    check((challenge(Data(t.utf8)) != nil) == (t == token))
}
print("PASS PDF, digest, 6 filter controls and challenge")
SWIFT
} | swift -swift-version 5 -
