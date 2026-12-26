#!/bin/sh
set -eu
src=helpers/deskhand/Deskhand.swift
echo "$PWD/$src"; shasum -a 256 "$src"
grep -q '^case "--agenda":' "$src" || { echo "FAIL fixed agenda dispatch absent"; exit 1; }
{
echo 'import Foundation'
sed -n '/^\/\/ BEGIN agenda policy/,/^\/\/ END agenda policy/p' "$src"
cat <<'SWIFT'
let body = ["AXWindow","AXScrollArea"]
let results = body + ["AXOutline","AXRow"]
precondition(agendaText(body) == .page)
precondition(agendaText(results) == .hit)
precondition(agendaText(["AXWindow","AXToolbar"]) == .ignore)
precondition(agendaText(["AXWindow","AXScrollArea","AXTable"]) == .ignore)
precondition(agendaText(["AXWindow","AXToolbar"] + results) == .ignore)
precondition(agendaText(["AXWindow","AXRow"] + body) == .ignore)
precondition(agendaResult("AXTable","Search Results"))
precondition(!agendaResult("AXTable","Thumbnails"))
precondition(!agendaResult("AXGroup","Search Results"))
for fault in ["ok","busy","launch","slot","duplicate","decoy","stale","identity","focus","quiet",
              "write","noop","timeout","unnamed","multiple","wrong","echo","close","after","drift"] {
    var actions = ""
    var sample = 0
    let receipt = agendaTrial(start: {
        if fault == "busy" { return false }
        actions += "O"
        return fault != "launch"
    }, observe: {
        sample += 1
        let after = actions.contains("W")
        var frame = AgendaFrame(window: 1)
        frame.pages = ["Cedar 14:30 UTC ROOM7", "Maple 16:00 UTC ROOM9"]
        if fault == "slot" { frame.pages.reverse(); frame.pages.removeLast() }
        if fault == "duplicate" { frame.pages += frame.pages }
        if fault == "decoy" { frame.pages = [] }
        frame.fields = [2]
        if sample > 1 && fault == "identity" { frame.fields = [3] }
        if after && fault == "drift" { frame.window = 4 }
        if fault == "focus" { frame.value = ""; return frame }
        frame.eligible = true
        frame.value = after && fault != "noop" ? "Cedar" : ""
        if fault == "stale" || (after && fault != "timeout") {
            frame.lists = 1
            frame.namedResults = fault != "unnamed"
            frame.rows = ["Cedar 14:30 UTC ROOM7"]
            if fault == "multiple" { frame.rows += frame.rows }
            if fault == "wrong" { frame.rows = ["Maple 16:00 UTC ROOM9"] }
            if fault == "echo" { frame.rows = ["Cedar"] }
        }
        return frame
    }, quiet: { !(fault == "quiet" && sample >= 2 || fault == "after" && actions.contains("C")) },
    write: { _ in actions += "W"; return fault != "write" },
    close: { _ in actions += "C"; return fault != "close" }, pause: {})
    let expected = fault == "busy" ? "" :
        ["ok","close","after"].contains(fault) ? "OWC" :
        ["write","noop","timeout","unnamed","multiple","wrong","echo","drift"].contains(fault) ? "OW" : "O"
    print(fault,actions,receipt)
    precondition(actions == expected && receipt.closed == (fault == "ok"), fault)
    precondition(receipt.slot == !["busy","launch","slot","duplicate","decoy"].contains(fault), fault)
    if ["timeout","unnamed"].contains(fault) { precondition(receipt.setter == "verified" && !receipt.result) }
    if ["write","noop","drift"].contains(fault) { precondition(receipt.setter == "uncertain") }
}
SWIFT
} | swift -swift-version 5 -
