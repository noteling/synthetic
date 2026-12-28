#!/bin/sh
# Only the pure model + handshake parser. Never run the app.
set -eu
v=helpers/deskhand4/AgendaViewer.swift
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
if grep -Eq 'activate\(|makeKey|makeFirstResponder|initialFirstResponder|super.accessibilityPerformPress' "$v"; then
    echo 'FAIL active viewer or default press'; exit 1
fi
# setActivationPolicy returns false when LSUIElement already made it accessory.
if grep 'setActivationPolicy(' "$v" | grep -vq '^_ = app.setActivationPolicy(.accessory)$'; then
    echo 'FAIL no-op activation policy treated as failure'; exit 1
fi
grep -q '^guard app.activationPolicy() == .accessory else' "$v" || { echo 'FAIL resulting policy unchecked'; exit 1; }
grep -q '^guard !app.isActive else { _exit(25) }$' "$v" || { echo 'FAIL active start unchecked'; exit 1; }
{
sed '/^\/\/ BEGIN GUI/,$d' "$v"
cat <<'SWIFT'
func check(_ ok: Bool, _ name: String) { if !ok { print("FAIL",name); exit(1) } }
for fault in ["ok","active","key","main","editor","wrong","double","early","late","repeat","manual"] {
    let p = PassiveActions()
    func sample(_ f: String) -> Bool {
        p.sample(active: f == "active", key: f == "key", main: f == "main", editing: f == "editor")
    }
    if ["active","key","main","editor"].contains(fault) {
        check(!sample(fault) && !sample("ok"), fault); continue
    }
    check(sample("ok"),fault)
    if fault == "early" { check(!p.press(),fault); continue }
    if fault == "wrong" { check(!p.assign("Maple"),fault); continue }
    check(p.assign("Cedar"),fault)
    if fault == "double" { check(!p.assign("Cedar"),fault); continue }
    if fault == "manual" { check(!p.receipt(),fault); continue }
    check(p.press(),fault)
    if fault == "repeat" { check(!p.press(),fault); continue }
    check(p.receipt() && p.clean,fault)
    if fault == "late" { check(!sample("key") && !p.clean,fault) }
}
print("PASS passive transitions")
SWIFT
} | swift -swift-version 5 -
