#!/bin/sh
# The Chrome try, offline. Three parts, none opens Chrome or shows a window:
# policy (scripted world), tree (production reader over synthetic AX nodes) and
# lifecycle (production start, pipe and quit against a windowless stand-in app).
# Run it from a live session: once the process responsible for this script has
# ended, the helper's own control refuses every start (controlInvalid).
set -eu
src=helpers/deskhand4/Deskhand.swift
echo "$PWD/$src"; shasum -a 256 "$src"
grep -q '^// BEGIN chrome policy' "$src" || { echo 'FAIL no chrome policy'; exit 1; }
dir=$(cd "$(mktemp -d)" && pwd -P)
lsreg=/System/Library/Frameworks/CoreServices.framework/Frameworks/LaunchServices.framework/Support/lsregister
trap '"$lsreg" -u "$dir/Standin.app" >/dev/null 2>&1 || true; rm -rf "$dir"' EXIT
# No program here may link the real accessibility API. Called from an unsigned
# program, it puts a macOS permission question on the owner's screen.
offline() {
    names=$(nm -u "$1") || { echo "FAIL can't inspect $1"; exit 1; }
    if printf '%s\n' "$names" | grep '_AX[A-Z]'; then echo "FAIL $1 would ask for accessibility"; exit 1; fi
}
# Values are set. The one press there is belongs to the planned checkbox: no menu, no key, no send button.
chrome=$(sed -n '/^\/\/ BEGIN chrome policy/,/^\/\/ MARK: main/p' "$src")
if printf '%s\n' "$chrome" | grep -n 'fixtureStep(\|[^a-zA-Z]finish(\|CGEvent\|ShowMenu\|dispatchKeyEvent\|Runtime\.'; then echo 'FAIL the Chrome part uses keys, menus or scripts'; exit 1; fi
[ "$(printf '%s\n' "$chrome" | grep -c 'PerformAction')" = 2 ] &&
    [ "$(printf '%s\n' "$chrome" | sed -n '/^    func show(/,/^    }$/p' | grep -c 'let status = AXUIElementPerformAction(fields\[i\], "AXScrollToVisible" as CFString)$')" = 1 ] &&
    [ "$(printf '%s\n' "$chrome" | sed -n '/^    private func press(/,/^    }$/p' | grep -c 'return AXUIElementPerformAction(el, kAXPressAction as CFString)$')" = 1 ] &&
    [ "$(printf '%s\n' "$chrome" | grep -v 'func press(' | grep -c '[^a-zA-Z]press(')" = 1 ] &&
    printf '%s\n' "$chrome" | grep 'let status = press(i)$' > /dev/null ||
    { echo 'FAIL the Chrome part presses more than its one checkbox, or does more than scroll'; exit 1; }
# The three outside it are in press(), fixtureStep() and finish(). A new one must be ruled out above first.
[ "$(grep -c 'PerformAction(' "$src")" = 5 ] || { echo 'FAIL another function presses'; exit 1; }
policy() {
    sed -n '/^func normalizeReadBack(/,/^}/p; /^func normalizeLabel(/,/^}/p' "$src"
    sed -n '/^func fixtureURL(/,/^}/p' "$src"
    sed -n '/^\/\/ BEGIN chrome policy/,/^\/\/ END chrome policy/p' "$src"
}

mkdir "$dir/a" "$dir/b" "$dir/c"
{ echo 'import Foundation; import CoreGraphics'; policy; cat <<'SWIFT'
let url = "http://127.0.0.1:8123/deskhand/" + String(repeating: "a", count: 32)
func options(_ mode: String = "fill", _ page: String = "5", _ settle: String = "1", _ launch: String = "5",
             _ ax: String = "attribute", at: String = url) -> ChromeOptions? {
    ChromeOptions([mode, at, "/p", page, settle, launch, ax], profileOK: { $0 == "/p" })
}
final class World: ChromeWorld {
    let fault: String, site: ChromeSite
    var now = 0.0, bound = false, trace = "", checks = 0, views = 0, writes = [Int](), pressed: Double?
    var wrote: Bool { !writes.isEmpty }
    init(_ fault: String, _ site: ChromeSite = .ours) { (self.fault, self.site) = (fault, site) }
    func seconds() -> Double { now }
    func pause() { now += 0.25 }
    func prepare() { trace += trace.hasSuffix("A") ? "" : "A" }
    func check() -> ChromeStop? {
        checks += 1
        switch fault {
        case "idleFirst": return .fail("notIdle")
        case "idleLater" where bound: return .fail("notIdle")
        case "front" where bound: return .end(.foreground)
        case "idleAfterWrite" where wrote: return .fail("notIdle")
        case "idleAfterWrite2" where writes.count == 2: return .fail("notIdle")
        default: return nil
        }
    }
    func launch() -> ChromeStop? {
        trace += "L"
        if fault == "unsigned" { return .fail("chromeSignature") }
        if fault == "refused" { return .end(.launchRefused) }
        if fault == "unknown" { return .end(.launchUnknown) }
        if fault == "control" { return .end(.controlInvalid) }
        bound = true
        return fault == "identity" ? .end(.identity) : nil
    }
    func view(record: Bool) -> ChromeView {
        views += 1
        if record { trace += "R" }
        var v = ChromeView(site)
        if fault == "noWindow" { return v }
        v.windows = 1
        if fault == "slow" && now < 2 { return v }
        if fault == "noPage" { return v }
        v.ours = fault == "manyPages" ? 2 : fault == "pageGone" && wrote ? 0 : 1
        if fault == "manyMatches" { (v.why, v.at) = ("manyMatches", 2); return v }
        v.found = site.fields.map { ChromeControl(role: $0.role, labels: [$0.label], value: "", usable: true) }
        if site.planned { return unseen(v, record) }
        if !site.echoes { return foreign(v) }
        v.texts = [chromeRest] + chromePlan.map { $0.start }
        for i in writes { v.found[i].value = chromePlan[i].text; v.texts[i + 1] = chromePlan[i].heard; v.found[i].usable = false }
        switch fault {
        case "notEligible": v.found[3].usable = false
        case "notEmpty": v.found[3].value = "x"
        case "unreadable": v.found[3].value = nil
        case "noMirror": v.texts.removeLast()
        case "twoMirrors": v.texts.append("Name heard: empty")
        case "boxOn": v.found[4].value = "on"
        case "boxMixed": v.found[4].value = "mixed"
        case "boxNoState": v.found[4].value = nil
        case "boxLocked": v.found[4].usable = false
        case "otherPage": v.stop = .end(.otherPage)
        case "password": v.stop = .fail("passwordField")
        // Between the look that found all well and the next write: views 1 and 3 pass, 2 and 4 come right before a write.
        case "changedBefore1" where views >= 2: v.found[3].value = "x"
        case "changedBefore2" where views >= 4: v.found[0].value = "x"
        case "swappedBefore2" where views >= 4: v.same = false
        // After the third write, with two fields done: both are gone, or the first lost its value and the second its line.
        case "cleared" where writes.count == 3:
            for i in writes { v.found[i].value = ""; v.texts[i + 1] = chromePlan[i].start }
        case "twoChanged" where writes.count == 3: v.found[0].value = "Cedar"; v.texts.remove(at: 2)
        case "passwordBefore2" where views >= 4: v.stop = .fail("passwordField")
        case "otherAtEnd" where record: v.stop = .end(.otherProcess)
        // Everything looks right, but one read failed.
        case "unread": v.unread = 1
        case "unreadFirst" where now < 2: v.unread = 1
        case "unreadBefore1" where views == 2: v.unread = 1
        case "unreadBefore2" where views >= 4: v.unread = 1
        case "unreadOnce" where views == 5: v.unread = 1
        case "unreadRecord" where record: v.unread = 1
        default: break
        }
        if writes.count == 5 {
            switch fault {
            case "boxEarly": v.texts[5] = chromePlan[4].start
            case "boxLate" where pressed == nil || now < pressed! + 0.5: pressed = pressed ?? now; v.texts[5] = chromePlan[4].start
            case "boxLineOnly": v.found[4].value = ""
            case "boxTwice": v.texts[5] = "Send me a copy heard: on, input events 2"
            case "boxOther": v.texts[0] = "Sent: no; changed otherwise: topic"
            case "boxClears": v.found[0].value = ""
            case "boxUnread": v.unread = 1
            default: break
            }
        }
        // From here on faults show after the second write, so one field is done and three never start.
        guard writes.count == 2 else { return v }
        switch fault {
        case "ignored": v.found[1].value = ""; v.texts[2] = "Email heard: empty"
        case "near": v.found[1].value! += " "
        case "mirrorStays": v.texts[2] = "Email heard: empty"
        case "mirrorGone": v.texts.remove(at: 2)
        case "firstChanged": v.found[0].value = "Cedar"
        case "nextFilled": v.found[2].value = "555"
        case "nextLocked": v.found[2].usable = false
        case "sent": v.texts[0] = "Sent: yes; changed otherwise: none"
        case "swapped": v.same = false
        case "vanished": (v.found, v.why, v.at) = ([], "noMatch", 1)
        case "secondPage": v.ours = 2
        case "unreadLater": (v.found, v.texts, v.stop) = ([], [], .end(.otherProcess))
        case "passwordLater": v.stop = .fail("passwordField")
        case "unreadAfter2": v.unread = 1
        default: break
        }
        return v
    }
    /// A page from a plan. Its fields 1 and 2 lie below the window's edge, and scrolling to one takes the others out of view.
    func unseen(_ page: ChromeView, _ record: Bool) -> ChromeView {
        var v = page
        for i in writes { v.found[i].value = site.fields[i].text; v.found[i].usable = false }
        for i in v.found.indices { v.found[i].shown = scrolled.isEmpty ? i == 0 : scrolled.contains(i) }
        // A ticked box, a password field and one without a name are all fine, as long as they stay.
        v.others = [ChromeControl(role: "AXCheckBox", labels: ["News"], value: "on"), ChromeControl(role: "AXTextField", labels: ["Password"], value: "password"),
                    ChromeControl(role: "AXPopUpButton", labels: [], value: "text Any")]
        if site.fields.isEmpty && fault == "nothing" { v.others = [] }
        switch fault {
        case "loading" where now < 2: v.others = Array(v.others.prefix(Int(now)))
        case "restless": v.others[2].value = "text \(now)"
        case "strangeValue": v.others[2].value = nil
        case "unticked" where writes.count == 2: v.others[0].value = ""
        case "nameless" where writes.count == 2: v.others[2].value = "text One"
        case "grew" where writes.count == 2: v.others.append(ChromeControl(role: "AXTextField", labels: ["Coupon"], value: "nothing"))
        case "grewFirst" where writes.count == 2: v.others.insert(ChromeControl(role: "AXTextField", labels: ["Coupon"], value: "nothing"), at: 0)
        case "shrank" where writes.count == 2: v.others.remove(at: 1)
        case "scrollChanges" where !scrolled.isEmpty: v.others[0].value = ""
        case "lockedLast": v.found[2].usable = false
        case "prefilled": v.found[2].value = "x"
        default: break
        }
        guard fault.hasPrefix("frame") else { return v }
        // Field i is at y = 100 i. The frame lies far below, unless the fault says when it is over which field.
        v.spots = site.fields.indices.map { CGRect(x: 0, y: 100 * $0, width: 200, height: 20) }
        func far(_ host: String = "maps.example.net") -> ChromeFrame {
            let box = CGRect(x: 0, y: 900, width: 300, height: 200)
            return ChromeFrame(host: host, box: box, around: box)
        }
        func over(_ i: Int) -> ChromeFrame { var f = far(); f.around = CGRect(x: 100, y: 100 * i + 10, width: 300, height: 20); return f }
        let held = now >= written + 0.75   // the look that finds the write is at once, the next one is a second later
        switch fault {
        case "frame late": v.frames = writes.isEmpty ? [] : [far()]
        case "frame gone": v.frames = writes.isEmpty ? [far()] : []
        case "frame swapped": v.frames = [far(writes.isEmpty ? "maps.example.net" : "chat.example.net")]
        case "frame grown": v.frames = [far()]; if wrote { v.frames[0].box!.size.height = 400 }
        case "frame moved": v.frames = [far()]; if wrote { v.frames[0].box!.origin.y = 700 }
        case "frame over 0": v.frames = [over(0)]
        case "frame over 1": v.frames = [over(1)]
        case "frame onto 0" where writes.count == 1: v.frames = [over(0)]
        case "frame across 0" where writes.count == 1 && !held: v.frames = [over(0)]
        case "frame onto 0 later" where writes.count == 1 && held: v.frames = [over(0)]
        case "frame unread": v.frames = [far()]; v.frames[0].box = nil
        case "frame, field unread": v.frames = [far()]; v.spots[0] = nil
        case "frame inside": v.frames = [far()]; v.incomplete = true
        case "frame lost in an unread look": v.frames = writes.count == 1 && !held ? [] : [far()]; v.unread = writes.count == 1 && !held ? 1 : 0
        case "frame at the end": v.frames = record ? [far()] : []
        default: v.frames = [far()]
        }
        return v
    }
    var written = 0.0
    /// A page that isn't ours: it says nothing about its fields, and has boxes, radio buttons and a time that nobody may change.
    func foreign(_ page: ChromeView) -> ChromeView {
        var v = page
        for i in writes { v.found[i].value = site.fields[i].text; v.found[i].usable = false }
        v.others = site.still.map { ChromeControl(role: $0[0], labels: [$0[1]], value: "") }
            + [ChromeControl(role: "AXTimeField", labels: ["Preferred delivery time"], value: "nothing")]
        if writes.count != counted { (counted, since) = (writes.count, now) }
        let later = now >= since + 0.75   // the look that finds the write is at once, the next one is a second later
        switch fault {
        case "ticked": v.others[3].value = "on"
        case "chosen": v.others[0].value = "on"
        case "mixed": v.others[4].value = "mixed"
        case "extra": v.others.append(ChromeControl(role: "AXCheckBox", labels: ["News"], value: ""))
        case "fewer": v.others.remove(at: 5)
        case "renamed": v.others[3].labels = ["Ham"]
        case "otherOrder": v.others.swapAt(0, 1)
        case "oddTime": v.others[6].value = nil
        case "tickedBefore1" where views >= 2: v.others[3].value = "on"
        case "timeBefore1" where views >= 2: v.others[6].value = "text 11:00"
        case "tickedAfter2" where writes.count == 2: v.others[3].value = "on"
        case "timeAfter2" where writes.count == 2: v.others[6].value = "text 11:00"
        case "newAfter2" where writes.count == 2: v.others.append(ChromeControl(role: "AXTextField", labels: ["Coupon"], value: "text "))
        case "tickedLast" where writes.count == 5: v.others[3].value = "on"
        case "never" where writes.count == 2: v.found[1].value = ""
        case "undone2" where writes.count == 2 && later: v.found[1].value = ""
        case "undone5" where writes.count == 5 && later: v.found[4].value = ""
        case "firstUndone" where writes.count == 5 && later: v.found[0].value = ""
        case "unreadSecond" where writes.count == 2 && later: v.unread = 1
        case "awaySecond" where writes.count == 2 && later: v.stop = .end(.otherPage)
        default: break
        }
        return v
    }
    var counted = 0, since = 0.0
    var scrolled = Set<Int>()
    func show(_ i: Int) -> Bool { trace += "s\(i)"; if fault != "scrollIgnored" { scrolled = [i] }; return fault != "scrollRefused" }
    func write(_ i: Int) -> Bool { trace += "\(i)"; writes.append(i); written = now; return !(fault == "writeRefused" && i == 1 || fault == "boxRefused" && i == 4) }
    func audit() -> ChromeStop? { trace += "I"; return fault == "listens" ? .end(.listener) : nil }
    func quit() -> [ChromeStop] {
        trace += "Q"
        return fault == "stays" ? [.end(.notQuit)] : fault == "both ends" ? [.end(.childrenLeft), .end(.quitForced)] : []
    }
    func untouched() -> ChromeStop? { trace += "U"; return fault == "othersLater" ? .end(.othersChanged) : nil }
    func settled() -> ChromeStop? { trace += "S"; return fault == "lateFront" ? .end(.foreground) : fault == "latePrompt" ? .end(.prompt) : nil }
}
var bad = 0
func expect(_ ok: Bool, _ what: String) { if !ok { bad += 1; print("FAIL", what) } }
// fault, mode, stage, fields (untouched, ?, verified), failure, planned field it is about, end, trace
let rows: [(String, String, String, String, String?, Int?, ChromeEnd?, String)] = [
    ("ok", "probe", "complete", "uuuuu", nil, nil, nil, "LRIQUS"),
    ("ok", "fill", "complete", "vvvvv", nil, nil, nil, "L01234RIQUS"),
    ("slow", "fill", "complete", "vvvvv", nil, nil, nil, "LA01234RIQUS"),
    ("idleFirst", "fill", "launch", "uuuuu", "notIdle", nil, nil, "QUS"),
    ("idleLater", "fill", "page", "uuuuu", "notIdle", nil, nil, "LRIQUS"),
    ("front", "fill", "page", "uuuuu", nil, nil, .foreground, "LIQUS"),
    ("unsigned", "fill", "launch", "uuuuu", "chromeSignature", nil, nil, "LQUS"),
    ("refused", "fill", "launch", "uuuuu", nil, nil, .launchRefused, "LQUS"),
    ("unknown", "fill", "launch", "uuuuu", nil, nil, .launchUnknown, "LQUS"),
    ("control", "fill", "launch", "uuuuu", nil, nil, .controlInvalid, "LQUS"),
    ("identity", "fill", "launch", "uuuuu", nil, nil, .identity, "LIQUS"),
    ("noWindow", "probe", "page", "uuuuu", "noWindow", nil, nil, "LARIQUS"),
    ("noPage", "probe", "page", "uuuuu", "noPage", nil, nil, "LARIQUS"),
    ("manyPages", "probe", "page", "uuuuu", "manyPages", nil, nil, "LARIQUS"),
    ("manyMatches", "fill", "page", "uuuuu", "manyMatches", 2, nil, "LARIQUS"),
    ("noMirror", "fill", "page", "uuuuu", "mirrorMismatch", 4, nil, "LARIQUS"),
    ("twoMirrors", "fill", "page", "uuuuu", "mirrorMismatch", 0, nil, "LARIQUS"),
    ("otherPage", "fill", "page", "uuuuu", nil, nil, .otherPage, "LIQUS"),
    ("password", "fill", "page", "uuuuu", "passwordField", nil, nil, "LRIQUS"),
    // The last field can't be filled, so the first isn't either.
    ("notEligible", "fill", "page", "uuuuu", "notEligible", 3, nil, "LARIQUS"),
    ("notEligible", "probe", "page", "uuuuu", "notEligible", 3, nil, "LARIQUS"),
    ("notEmpty", "fill", "page", "uuuuu", "notEmpty", 3, nil, "LARIQUS"),
    ("unreadable", "fill", "page", "uuuuu", "notEmpty", 3, nil, "LARIQUS"),
    // A look with a failed read never passes. While waiting there is another look, right before a write there isn't.
    ("unread", "probe", "page", "uuuuu", "unreadable", nil, nil, "LARIQUS"),
    ("unread", "fill", "page", "uuuuu", "unreadable", nil, nil, "LARIQUS"),
    ("unreadFirst", "fill", "complete", "vvvvv", nil, nil, nil, "LA01234RIQUS"),
    ("unreadBefore1", "fill", "field", "uuuuu", "unreadable", nil, nil, "LRIQUS"),
    ("unreadBefore2", "fill", "field", "?uuuu", "unreadable", nil, nil, "L0RIQUS"),
    ("unreadAfter2", "fill", "readback", "??uuu", "unreadable", nil, nil, "L01ARIQUS"),
    ("unreadOnce", "fill", "complete", "vvvvv", nil, nil, nil, "L01A234RIQUS"),
    ("unreadRecord", "fill", "complete", "vvvvv", nil, nil, nil, "L01234RIQUS"),
    ("changedBefore1", "fill", "field", "uuuuu", "notEmpty", 3, nil, "LRIQUS"),
    ("changedBefore2", "fill", "field", "?uuuu", "valueMismatch", 0, nil, "L0RIQUS"),
    ("passwordBefore2", "fill", "field", "vuuuu", "passwordField", nil, nil, "L0RIQUS"),
    ("writeRefused", "fill", "write", "v?uuu", "writeRefused", 1, nil, "L01RIQUS"),
    ("idleAfterWrite", "fill", "readback", "?uuuu", "notIdle", nil, nil, "L0RIQUS"),
    ("ignored", "fill", "readback", "v?uuu", "valueMismatch", 1, nil, "L01ARIQUS"),
    ("near", "fill", "readback", "v?uuu", "valueMismatch", 1, nil, "L01ARIQUS"),
    ("mirrorStays", "fill", "readback", "v?uuu", "mirrorMismatch", 1, nil, "L01ARIQUS"),
    ("mirrorGone", "fill", "readback", "v?uuu", "mirrorMismatch", 1, nil, "L01ARIQUS"),
    ("firstChanged", "fill", "readback", "??uuu", "valueMismatch", 0, nil, "L01ARIQUS"),
    ("nextFilled", "fill", "readback", "v?uuu", "notEmpty", 2, nil, "L01ARIQUS"),
    ("nextLocked", "fill", "readback", "v?uuu", "notEligible", 2, nil, "L01ARIQUS"),
    ("sent", "fill", "readback", "v?uuu", "restChanged", nil, nil, "L01ARIQUS"),
    ("swapped", "fill", "readback", "??uuu", "fieldChanged", nil, nil, "L01ARIQUS"),
    ("vanished", "fill", "readback", "??uuu", "noMatch", 1, nil, "L01ARIQUS"),
    // Verified means the last look still shows it, whichever field the failure is about and also when it names none.
    ("swappedBefore2", "fill", "field", "?uuuu", "fieldChanged", nil, nil, "L0RIQUS"),
    ("cleared", "fill", "readback", "???uu", "valueMismatch", 0, nil, "L012ARIQUS"),
    ("twoChanged", "fill", "readback", "???uu", "valueMismatch", 0, nil, "L012ARIQUS"),
    ("secondPage", "fill", "readback", "??uuu", "manyPages", nil, nil, "L01ARIQUS"),
    ("unreadLater", "fill", "readback", "??uuu", nil, nil, .otherProcess, "L01IQUS"),
    // No look after the write: the one just before it counts.
    ("idleAfterWrite2", "fill", "readback", "v?uuu", "notIdle", nil, nil, "L01RIQUS"),
    ("passwordLater", "fill", "readback", "v?uuu", "passwordField", nil, nil, "L01RIQUS"),
    ("pageGone", "fill", "readback", "?uuuu", "noPage", nil, nil, "L0ARIQUS"),
    ("stays", "fill", "complete", "vvvvv", nil, nil, .notQuit, "L01234RIQUS"),
    ("both ends", "probe", "complete", "uuuuu", nil, nil, .childrenLeft, "LRIQUS"),
    ("lateFront", "fill", "complete", "vvvvv", nil, nil, .foreground, "L01234RIQUS"),
    ("latePrompt", "probe", "complete", "uuuuu", nil, nil, .prompt, "LRIQUS"),
    ("otherAtEnd", "probe", "complete", "uuuuu", nil, nil, .otherProcess, "LRIQUS"),
    ("listens", "probe", "complete", "uuuuu", nil, nil, .listener, "LRIQUS"),
    ("othersLater", "probe", "complete", "uuuuu", nil, nil, .othersChanged, "LRIQUS"),
    // The checkbox, last. One that is on already, or in a state we don't know, refuses the whole form.
    ("boxOn", "fill", "page", "uuuuu", "notEmpty", 4, nil, "LARIQUS"),
    ("boxMixed", "fill", "page", "uuuuu", "notEmpty", 4, nil, "LARIQUS"),
    ("boxNoState", "fill", "page", "uuuuu", "notEmpty", 4, nil, "LARIQUS"),
    ("boxLocked", "fill", "page", "uuuuu", "notEligible", 4, nil, "LARIQUS"),
    // Chrome says on at once. Without the page's line that proves nothing, and the line alone doesn't either.
    ("boxEarly", "fill", "readback", "vvvv?", "mirrorMismatch", 4, nil, "L01234ARIQUS"),
    ("boxLate", "fill", "complete", "vvvvv", nil, nil, nil, "L01234ARIQUS"),
    ("boxLineOnly", "fill", "readback", "vvvv?", "valueMismatch", 4, nil, "L01234ARIQUS"),
    ("boxTwice", "fill", "readback", "vvvv?", "mirrorMismatch", 4, nil, "L01234ARIQUS"),
    ("boxRefused", "fill", "write", "vvvv?", "writeRefused", 4, nil, "L01234RIQUS"),
    ("boxOther", "fill", "readback", "vvvv?", "restChanged", nil, nil, "L01234ARIQUS"),
    ("boxClears", "fill", "readback", "?vvv?", "valueMismatch", 0, nil, "L01234ARIQUS"),
    ("boxUnread", "fill", "readback", "?????", "unreadable", nil, nil, "L01234ARIQUS"),
]
for (fault, mode, stage, fields, failure, at, end, trace) in rows {
    let w = World(fault)
    let r = chromeTry(options(mode)!, w)
    let states = r.fields.map { $0 == "uncertain" ? "?" : String($0.prefix(1)) }.joined()
    let good = r.stage == stage && states == fields && r.failure == failure && r.at == at && r.end == end && w.trace == trace
        && r.done == (stage == "complete" && failure == nil && end == nil) && Set(w.writes).count == w.writes.count
        && r.quit == !["stays", "both ends"].contains(fault)
    expect(good, "\(fault) \(mode): \(r) \(w.trace)")
}
// A page that confirms nothing. r: read back, never verified. Each write is seen twice, a second apart, before the next one.
let real = options("fill", at: "httpbin")!
let foreign: [(String, String, String, String, String?, Int?, ChromeEnd?, String)] = [
    ("ok", "probe", "complete", "uuuuu", nil, nil, nil, "LRIQUS"),
    ("ok", "fill", "complete", "rrrrr", nil, nil, nil, "L01234RIQUS"),
    // What we leave alone must be there, all of it, off, and of a kind we can compare.
    ("ticked", "fill", "page", "uuuuu", "restChanged", nil, nil, "LARIQUS"),
    ("ticked", "probe", "page", "uuuuu", "restChanged", nil, nil, "LARIQUS"),
    ("chosen", "fill", "page", "uuuuu", "restChanged", nil, nil, "LARIQUS"),
    ("mixed", "fill", "page", "uuuuu", "restChanged", nil, nil, "LARIQUS"),
    ("extra", "fill", "page", "uuuuu", "restChanged", nil, nil, "LARIQUS"),
    ("fewer", "fill", "page", "uuuuu", "restChanged", nil, nil, "LARIQUS"),
    ("renamed", "fill", "page", "uuuuu", "restChanged", nil, nil, "LARIQUS"),
    ("otherOrder", "fill", "page", "uuuuu", "restChanged", nil, nil, "LARIQUS"),
    ("oddTime", "fill", "page", "uuuuu", "restChanged", nil, nil, "LARIQUS"),
    // And stay so, from the look that found the form ready to the last one.
    ("tickedBefore1", "fill", "field", "uuuuu", "restChanged", nil, nil, "LRIQUS"),
    ("timeBefore1", "fill", "field", "uuuuu", "restChanged", nil, nil, "LRIQUS"),
    ("tickedAfter2", "fill", "readback", "r?uuu", "restChanged", nil, nil, "L01ARIQUS"),
    ("timeAfter2", "fill", "readback", "r?uuu", "restChanged", nil, nil, "L01ARIQUS"),
    ("newAfter2", "fill", "readback", "r?uuu", "restChanged", nil, nil, "L01ARIQUS"),
    ("tickedLast", "fill", "readback", "rrrr?", "restChanged", nil, nil, "L01234ARIQUS"),
    ("never", "fill", "readback", "r?uuu", "valueMismatch", 1, nil, "L01ARIQUS"),
    // Seen once and gone a second later.
    ("undone2", "fill", "readback", "r?uuu", "valueMismatch", 1, nil, "L01RIQUS"),
    ("undone5", "fill", "readback", "rrrr?", "valueMismatch", 4, nil, "L01234RIQUS"),
    ("firstUndone", "fill", "readback", "?rrr?", "valueMismatch", 0, nil, "L01234RIQUS"),
    ("unreadSecond", "fill", "readback", "??uuu", "unreadable", nil, nil, "L01RIQUS"),
    ("awaySecond", "fill", "readback", "r?uuu", nil, nil, .otherPage, "L01IQUS"),
]
for (fault, mode, stage, fields, failure, at, end, trace) in foreign {
    let w = World(fault, .httpbin)
    let r = chromeTry(options(mode, at: "httpbin")!, w)
    let states = r.fields.map { $0 == "uncertain" ? "?" : String($0.prefix(1)) }.joined()
    let stopped = r.stage == stage && r.failure == failure && r.at == at && r.end == end && r.done == (stage == "complete")
    let unsaid = r.marks["verified"] == nil && !r.fields.contains("verified") && r.setter != "verified"
    expect(stopped && unsaid && states == fields && w.trace == trace, "httpbin \(fault) \(mode): \(r) \(w.trace)")
}
// A page nobody knew before. s: scrolled to that field. K at the end: the window stays, nothing is asked to quit.
func plan(_ fields: [[String: String]], _ at: String = "https://example.com/form") -> Data {
    try! JSONSerialization.data(withJSONObject: ["url": at, "fields": fields])
}
let three = [["label": "First name", "kind": "line", "text": "Cedar"], ["label": "Notes", "kind": "lines", "text": "One\nTwo"], ["label": "I agree", "kind": "tick", "text": "on"]]
func planned(_ mode: String = "fill", _ data: Data? = plan(three), keep: Bool = false) -> ChromeOptions? {
    ChromeOptions([mode, "/r/plan-1.json", "/p", "5", "1", "5", "attribute"] + (keep ? ["keep"] : []), profileOK: { $0 == "/p" }, load: { $0 == "/r/plan-1.json" ? data : nil })
}
let unseen: [(String, Bool, String, String, String?, Int?, String?, ChromeEnd?, String)] = [
    ("ok", false, "complete", "rrr", nil, nil, nil, nil, "L0s11s22RIQUS"),
    ("ok", true, "complete", "rrr", nil, nil, nil, nil, "L0s11s22RIUSK"),
    ("loading", true, "complete", "rrr", nil, nil, nil, nil, "L0s11s22RIUSK"),
    ("restless", true, "page", "uuu", "stillChanging", nil, nil, nil, "LRIQUS"),
    ("strangeValue", true, "page", "uuu", "restUnknown", nil, nil, nil, "LARIQUS"),
    // Before the first write nothing is worth keeping. One field that can't be filled stops all of them.
    ("lockedLast", true, "page", "uuu", "notEligible", 2, nil, nil, "LARIQUS"),
    ("prefilled", true, "page", "uuu", "notEmpty", 2, nil, nil, "LARIQUS"),
    // Out of view: scroll once, look again, write only what is in view.
    ("scrollRefused", true, "scroll", "ruu", "notShown", 1, nil, nil, "L0s1RIUSK"),
    ("scrollIgnored", true, "scroll", "ruu", "notShown", 1, nil, nil, "L0s1ARIUSK"),
    ("scrollIgnored", false, "scroll", "ruu", "notShown", 1, nil, nil, "L0s1ARIQUS"),
    ("scrollChanges", true, "scroll", "ruu", "restChanged", nil, "News", nil, "L0s1ARIUSK"),
    // Something else changed: named, not repaired, and the window stays for the person.
    ("unticked", true, "readback", "r?u", "restChanged", nil, "News", nil, "L0s11ARIUSK"),
    ("nameless", true, "readback", "r?u", "restChanged", nil, "AXPopUpButton", nil, "L0s11ARIUSK"),
    ("grew", true, "readback", "r?u", "restChanged", nil, "Coupon", nil, "L0s11ARIUSK"),
    ("grewFirst", true, "readback", "r?u", "restChanged", nil, "Coupon", nil, "L0s11ARIUSK"),
    ("shrank", true, "readback", "r?u", "restChanged", nil, "Password", nil, "L0s11ARIUSK"),
    ("idleAfterWrite", true, "readback", "?uu", "notIdle", nil, nil, nil, "L0RIUSK"),
    ("writeRefused", true, "write", "r?u", "writeRefused", 1, nil, nil, "L0s11RIUSK"),
    // What ends the kit closes Chrome as before, also when it shows only at the end.
    ("listens", true, "complete", "rrr", nil, nil, nil, .listener, "L0s11s22RIQUS"),
    ("lateFront", true, "complete", "rrr", nil, nil, nil, .foreground, "L0s11s22RIUSQUS"),
    ("othersLater", true, "complete", "rrr", nil, nil, nil, .othersChanged, "L0s11s22RIUSQUS"),
    ("unsigned", true, "launch", "uuu", "chromeSignature", nil, nil, nil, "LQUS"),
    // A frame that covers nothing stops nothing, also one that comes, goes or changes on the way.
    ("frame", true, "complete", "rrr", nil, nil, nil, nil, "L0s11s22RIUSK"),
    ("frame inside", true, "complete", "rrr", nil, nil, nil, nil, "L0s11s22RIUSK"),
    ("frame late", true, "complete", "rrr", nil, nil, nil, nil, "L0s11s22RIUSK"),
    ("frame gone", true, "complete", "rrr", nil, nil, nil, nil, "L0s11s22RIUSK"),
    ("frame swapped", true, "complete", "rrr", nil, nil, nil, nil, "L0s11s22RIUSK"),
    ("frame grown", true, "complete", "rrr", nil, nil, nil, nil, "L0s11s22RIUSK"),
    ("frame moved", true, "complete", "rrr", nil, nil, nil, nil, "L0s11s22RIUSK"),
    ("frame lost in an unread look", true, "complete", "rrr", nil, nil, nil, nil, "L0As11s22RIUSK"),
    ("frame at the end", true, "complete", "rrr", nil, nil, nil, nil, "L0s11s22RIUSK"),
    // Over the field that is next: not written. Over another planned field: the ones before it are filled.
    ("frame over 0", true, "field", "uuu", "frameCovers", 0, nil, nil, "LRIQUS"),
    ("frame over 1", true, "scroll", "ruu", "frameCovers", 1, nil, nil, "L0s1RIUSK"),
    ("frame unread", true, "field", "uuu", "frameCovers", 0, nil, nil, "LRIQUS"),
    ("frame, field unread", true, "field", "uuu", "frameCovers", 0, nil, nil, "LRIQUS"),
    // Over the field that was just written, at once or a second later.
    ("frame onto 0", true, "readback", "?uu", "frameCovers", 0, nil, nil, "L0RIUSK"),
    ("frame across 0", true, "readback", "?uu", "frameCovers", 0, nil, nil, "L0RIUSK"),
    ("frame onto 0 later", true, "readback", "?uu", "frameCovers", 0, nil, nil, "L0RIUSK"),
]
for (fault, keep, stage, fields, failure, at, other, end, trace) in unseen {
    let o = planned(keep: keep)!
    let w = World(fault, o.site)
    let r = chromeTry(o, w)
    let states = r.fields.map { $0 == "uncertain" ? "?" : String($0.prefix(1)) }.joined()
    let kept = trace.hasSuffix("K")
    expect(r.stage == stage && states == fields && r.failure == failure && r.at == at && r.other == other && r.end == end
        && w.trace + (r.kept ? "K" : "") == trace && r.kept == kept && r.quit == !kept && r.done == (stage == "complete" && end == nil), "plan \(fault) \(keep): \(r) \(w.trace)")
    // The report tells of the last look's frames, and whether any later look had others than the first.
    let count = !fault.hasPrefix("frame") || fault == "frame gone" ? 0 : 1
    let changed = ["frame late", "frame gone", "frame swapped", "frame grown", "frame at the end"].contains(fault)
    expect(r.frames.count == count && r.framesChanged == changed && r.incomplete == (fault == "frame inside"), "plan \(fault), told: \(r.embedded)")
}
do {   // which rectangles touch a field at 100, 100, 200 wide and 20 high
    let field = CGRect(x: 100, y: 100, width: 200, height: 20), away = CGRect(x: 0, y: 900, width: 10, height: 10)
    for (name, box, hit) in [("inside", CGRect(x: 150, y: 105, width: 5, height: 5), true), ("around", CGRect(x: 0, y: 0, width: 900, height: 900), true), ("at its corner", CGRect(x: 299, y: 119, width: 50, height: 50), true),
                             ("beside", CGRect(x: 300, y: 100, width: 50, height: 20), false), ("before", CGRect(x: 0, y: 100, width: 100, height: 20), false), ("below", CGRect(x: 100, y: 120, width: 200, height: 50), false), ("above", CGRect(x: 100, y: 0, width: 200, height: 100), false),
                             ("no width", CGRect(x: 150, y: 100, width: 0, height: 20), false), ("no height", CGRect(x: 100, y: 110, width: 200, height: 0), false), ("unread", nil, true)] as [(String, CGRect?, Bool)] {
        expect(ChromeFrame(box: box, around: away).covers(field) == hit && ChromeFrame(box: away, around: box).covers(field) == hit, "a frame \(name)")
        expect(ChromeFrame(box: box, around: away).covers(nil), "a field that can't be read, \(name)")
        // An empty one says nothing about the other: the frame's page can be empty inside an element that isn't, and the other way round.
        for empty in [CGRect(x: 150, y: 105, width: 0, height: 0), CGRect(x: 150, y: 100, width: 0, height: 20)] {
            expect(ChromeFrame(box: empty, around: box).covers(field) == hit && ChromeFrame(box: box, around: empty).covers(field) == hit, "a frame \(name), beside an empty box")
        }
    }
    var v = ChromeView(planned()!.site)
    expect(!v.covered(0), "no frame, no box")
    v.frames = [ChromeFrame(box: away, around: away)]
    expect(v.covered(0), "a frame and no box of the field")
    v.spots = [field]
    expect(!v.covered(0) && v.covered(1), "the field's own box")
}
for (at, host) in [("https://www.google.com/maps/embed?pb=secret", "www.google.com"), ("HTTP://Chat.Example.NET:8443/x", "chat.example.net"), ("https://me:pw@a.example.com/", "a.example.com"), ("http://127.0.0.1:8123/deskhand/x", "127.0.0.1"),
                   ("about:srcdoc", "unknown"), ("about:blank", "unknown"), ("", "unknown"), ("chrome-error://chromewebdata/", "unknown"), ("data:text/html,https://a.example.com/", "unknown"), ("file:///etc/hosts", "unknown"),
                   ("https://", "unknown"), ("https://a b/", "unknown"), ("https://ignore%20this.example/", "unknown"), ("https://[::1]/", "unknown")] {
    expect(chromeFrameHost(at) == host, "a frame's host in \(at): \(chromeFrameHost(at))")
}
for (name, frames, controls, buttons, want) in [("none", [], [[0], [2]], [], false), ("between", [[1]], [[0], [2]], [], true), ("before", [[0]], [[1], [2]], [], false), ("between, found in another order", [[1]], [[2], [0]], [], true), ("after", [[3]], [[1], [2]], [], false),
        ("deeper, between", [[1, 4, 0]], [[0], [2]], [], true), ("deeper, after", [[2, 0, 0, 1]], [[0, 9], [1]], [], false), ("two-digit places", [[10]], [[2], [9]], [], false), ("between the last field and Send", [[3]], [[1], [2]], [[4]], true), ("after Send", [[5]], [[1], [2]], [[4]], false),
        ("one field", [[0]], [[1]], [], false), ("no field", [[0]], [], [], true), ("no field, only a button", [[5]], [], [[1]], true), ("nothing", [], [], [], false), ("one of two", [[9], [1]], [[0], [2]], [], true)] as [(String, [[Int]], [[Int]], [[Int]], Bool)] {
    expect(chromeIncomplete(frames, controls, buttons) == want, "the form's frame: \(name)")
}
do {
    var r = ChromeReceipt(planned()!.site)
    r.frames = (0..<25).map { ChromeFrame(host: "h\($0)", box: $0 == 0 ? nil : CGRect(x: 1, y: 2, width: 30.6, height: 40)) }
    let said = r.embedded, rows = said["frames"] as! [[String: Any]]
    expect(rows.count == 20 && said["frameCount"] as? Int == 25 && rows[0].count == 1 && rows[1]["host"] as? String == "h1" && rows[1]["width"] as? Int == 30 && rows[1]["height"] as? Int == 40 && JSONSerialization.isValidJSONObject(said), "the frames' report \(said)")
}
for (fault, data, want) in [("ok", plan([]), nil), ("nothing", plan([]), "noControls"), ("loading", plan(three), nil)] as [(String, Data, String?)] {
    let o = planned("probe", data)!, w = World(fault, o.site), r = chromeTry(o, w)
    expect(r.failure == want && r.setter == "untouched" && r.done == (want == nil) && r.quit && w.writes.isEmpty && w.scrolled.isEmpty, "look \(fault): \(r)")
}
// A fixed form never scrolls: one that isn't in view is refused as before.
expect(planned("fill", plan([])) == nil && planned("probe", keep: true) == nil && planned("fill", nil) == nil, "a fill without fields, a look that keeps, no plan")
for a in [["fill", url], ["fill", "httpbin"]] {
    expect(ChromeOptions(a + ["/p", "5", "1", "5", "attribute", "keep"], profileOK: { _ in true }) == nil, "\(a[1]) kept")
    expect(ChromeOptions(a + ["/p", "5", "1", "5", "attribute", "close"], profileOK: { _ in true }) == nil, "another eighth word")
}
expect(ChromeOptions(["fill", "/r/plan-1.json", "/p", "5", "1", "5", "attribute", "close"], profileOK: { _ in true }, load: { _ in plan(three) }) == nil, "another eighth word for a plan")
do {
    let o = planned()!
    expect(o.url == "https://example.com/form" && o.site.host == "example.com" && o.site.proof == "readBack" && !o.keep && planned(keep: true)!.keep, "plan")
    expect(o.arguments.filter { $0.contains("resolver") } == ["--host-resolver-rules=MAP * ~NOTFOUND , EXCLUDE example.com"] && !o.arguments.contains { $0.contains("/form") }, "plan's arguments")
    expect(o.site.fields == [ChromeField(label: "First name", role: "AXTextField", text: "Cedar"), ChromeField(label: "Notes", role: "AXTextArea", text: "One\nTwo"), ChromeField(label: "I agree", role: "AXCheckBox", text: "on")], "plan's fields")
}
for (at, host) in [("https://www.w3.org/WAI/tutorials/forms/labels/", "www.w3.org"), ("https://www.selenium.dev/selenium/web/web-form.html", "www.selenium.dev"), ("https://a.example.com/x?y=1&z=%20", "a.example.com"), (url, "127.0.0.1"),
                   ("http://example.com/", nil), ("https://example.com", nil), ("https://example.com:8443/", nil), ("https://me@example.com/", nil), ("https://example.com/#x", nil), ("https://127.0.0.1/", nil),
                   ("https://localhost/", nil), ("https://printer.local/", nil), ("https://box.lan/", nil), ("https://EXAMPLE.com/", nil), ("https://example.com/a b", nil), ("https://example.com/\n", nil), ("https://-a.com/", nil),
                   ("https://a..com/", nil), ("https://exämple.com/", nil), ("file:///etc/hosts", nil), ("javascript:alert(1)", nil), ("https://example.com , EXCLUDE */", nil), ("https://example.com/" + String(repeating: "a", count: 1000), nil), ("", nil)] as [(String, String?)] {
    expect(chromeHost(at) == host && planned("fill", plan(three, at))?.site.host == host, "address \(at.prefix(60))")
}
func one(_ label: String = "Name", _ kind: String = "line", _ text: String = "x") -> [String: String] { ["label": label, "kind": kind, "text": text] }
for (what, fields, ok) in [("plain", [one()], true), ("twelve", (1...12).map { one("Field \($0)") }, true), ("thirteen", (1...13).map { one("Field \($0)") }, false), ("twice", [one(), one()], false),
                           ("no label", [one("")], false), ("a label as the page writes it", [one("Name:")], false), ("a label with a new line", [one("Na\nme")], false), ("a label that turns round", [one("Na\u{202E}me")], false),
                           ("a hidden letter", [one("Na\u{200B}me")], false), ("an emoji", [one("Name", "line", "\u{1F600}")], true), ("another kind", [one("Name", "choice")], false), ("no text", [one("Name", "line", "")], false),
                           ("a new line in one line", [one("Name", "line", "a\nb")], false), ("two lines", [one("Name", "lines", "a\nb")], true), ("a carriage return", [one("Name", "lines", "a\r\nb")], false), ("a tab", [one("Name", "lines", "a\tb")], false),
                           ("long", [one("Name", "lines", String(repeating: "a", count: 2001))], false), ("a box off", [one("Name", "tick", "")], false), ("a box with a text", [one("Name", "tick", "yes")], false),
                           ("one word more", [one().merging(["role": "x"]) { a, _ in a }], false), ("a card", [one("Name", "line", "4111 1111 1111 1111")], false), ("a card in a text", [one("Name", "lines", "pay with\n4111-1111-1111-1111 now")], false)] as [(String, [[String: String]], Bool)] {
    expect((planned("fill", plan(fields)) != nil) == ok, "plan: " + what)
}
for raw in ["", "[]", "{}", "{\"url\":\"https://example.com/\"}", "{\"url\":\"https://example.com/\",\"fields\":[],\"x\":1}", "{\"url\":1,\"fields\":[]}", "{\"url\":\"https://example.com/\",\"fields\":[{\"label\":\"a\",\"kind\":\"line\",\"text\":1}]}"] {
    expect(planned("probe", Data(raw.utf8)) == nil, "plan file \(raw)")
}
for (text, card) in [("4111111111111111", true), ("4111 1111 1111 1111", true), ("4111-1111-1111-1111", true), ("4111.1111.1111.1111", true), ("x4111111111111111x", true), ("004111111111111111", true), ("5500 0000 0000 0004", true), ("3400 0000 0000 009", true), ("4222222222222", true),
                     ("4111 1111 1111 1112", false), ("411111111111", false), ("555-0100", false), ("+1 (555) 010-0100", false), ("4111  1111  1111  1111", false), ("2026-12-29", false), ("", false),
                     // Twelve and twenty digits, right by the sum alone.
                     (String(repeating: "0", count: 12), false), (String(repeating: "0", count: 20), false), (String(repeating: "0", count: 19), true),
                     // Other groups around it: a security code, an expiry date, a count.
                     ("4111 1111 1111 1111 123", true), ("4111 1111 1111 1111 12/27", true), ("4111 1111 1111 1111\n12/27", true), ("4111111111111111 12/27 123", true),
                     ("2 4111 1111 1111 1111", true), ("4111 1111 1111 1111, 12/27", true), ("4111 1111 1111 1112 12/27", false), ("4111111111111112 123", false)] {
    expect(chromeCard(text) == card, "card \(text)")
}
// The cases that the worker's test reads too: what it lets through, the helper must take, and the other way round.
do {
    let cases = try! JSONSerialization.jsonObject(with: FileManager.default.contents(atPath: "tests/deskhand_plans.json")!) as! [String: [[Any]]]
    for one in cases["addresses"]! { expect((planned("fill", plan(three, one[0] as! String)) != nil) == (one[1] as! Bool), "shared address \(one)") }
    for one in cases["cards"]! { expect(chromeCard(one[0] as! String) == (one[1] as! Bool), "shared card \(one)") }
    for one in cases["plans"]! {
        let data = try! JSONSerialization.data(withJSONObject: ["url": "https://example.com/form", "fields": one[1]])
        expect((planned("fill", data) != nil) == (one[2] as! Bool), "shared plan \(one)")
    }
    expect(cases["addresses"]!.count > 20 && cases["cards"]!.count > 20 && cases["plans"]!.count > 20, "shared cases")
}
// The file itself: ours alone, small, no link, and only under the name the worker gives it.
do {
    let folder = NSTemporaryDirectory() + "deskhand-plan-" + UUID().uuidString
    let real = URL(fileURLWithPath: folder).resolvingSymlinksInPath().path
    try! FileManager.default.createDirectory(atPath: folder, withIntermediateDirectories: true)
    func put(_ name: String, _ mode: Int, _ data: Data = plan(three)) -> String {
        FileManager.default.createFile(atPath: real + "/" + name, contents: data)
        try! FileManager.default.setAttributes([.posixPermissions: mode], ofItemAtPath: real + "/" + name)
        return real + "/" + name
    }
    expect(chromePlanFile(put("plan-1.json", 0o600)) == plan(three) || chromePlanFile(real + "/plan-1.json").flatMap(ChromeSite.planned) == ChromeSite.planned(plan(three)), "plan file")
    expect(ChromeSite.asked(real + "/plan-1.json")?.fields.count == 3, "plan file as a site")
    expect(chromePlanFile(put("plan-2.json", 0o644)) == nil && chromePlanFile(put("other.json", 0o600)) == nil, "a shared plan file, another name")
    expect(chromePlanFile(put("plan-3.json", 0o600, Data(count: 65537))) == nil && chromePlanFile(put("plan-4.json", 0o600, Data())) == nil && chromePlanFile(real + "/plan-9.json") == nil, "plan file's size")
    symlink(real + "/plan-1.json", real + "/plan-5.json")
    expect(chromePlanFile(real + "/plan-5.json") == nil, "a link")
    try! FileManager.default.removeItem(atPath: folder)
}
// What a person's window can meet: only its end, and only when that is certain.
final class Left: ChromeKept {
    var answers: [Int?], lives: Int, trace = ""
    init(_ answers: [Int?], lives: Int = 99) { (self.answers, self.lives) = (answers, lives) }
    func alive() -> Bool { lives -= 1; return lives >= 0 }
    func windows() -> Int? { trace += "w"; return answers.isEmpty ? (trace.count > 40 ? 0 : 1) : answers.removeFirst() }   // a wait that never ends is a failure, not a hang
    func rest() { trace += "r" }
    func close() { trace += "C" }
}
for (answers, lives, trace) in [([0, 0, 0], 99, "rwrwrwC"), ([1, 0, 0, 0], 99, "rwrwrwrwC"), ([0, 0, 1, 0, 0, 0], 99, "rwrwrwrwrwrwC"), ([0, 0, nil, 0, 0, 0], 99, "rwrwrwrwrwrwC"),
                                ([nil, nil, nil, nil], 4, "rwrwrwrwC"), ([1, 1], 2, "rwrwC"), ([2, 1], 5, "rwrwrwrwrwC"), ([], 0, "C")] as [([Int?], Int, String)] {
    let left = Left(answers, lives: lives)
    chromeKeep(left)
    expect(left.trace == trace, "kept \(answers): \(left.trace)")
}
// How many pages Chrome says it has. Only a whole, well-formed list is a number; everything else is "can't tell", never none.
func pagesIn(_ json: String) -> Int? { chromePages(try! JSONSerialization.jsonObject(with: Data(json.utf8)) as? [String: Any]) }
for (json, pages) in [(#"{"result":{"targetInfos":[]}}"#, 0), (#"{"result":{"targetInfos":[{"type":"page"}]}}"#, 1), (#"{"result":{"targetInfos":[{"type":"page"},{"type":"iframe"},{"type":"page"}]}}"#, 2),
                      (#"{"result":{"targetInfos":[{"type":"service_worker"},{"type":"other"}]}}"#, 0), (#"{"result":{}}"#, nil), (#"{}"#, nil), (#"{"error":{"code":-32000}}"#, nil),
                      (#"{"error":{"code":-32000},"result":{"targetInfos":[]}}"#, nil), (#"{"result":{"targetInfos":[{}]}}"#, nil), (#"{"result":{"targetInfos":[{"type":1}]}}"#, nil),
                      (#"{"result":{"targetInfos":[{"type":"other"},{"title":"x"}]}}"#, nil), (#"{"result":{"targetInfos":["page"]}}"#, nil), (#"{"result":{"targetInfos":7}}"#, nil), (#"{"result":[]}"#, nil)] as [(String, Int?)] {
    expect(pagesIn(json) == pages, "pages in \(json)")
}
expect(chromePages(nil) == nil, "pages without an answer")
expect(real.url == "https://httpbin.org/forms/post" && real.site == .httpbin && options()!.site == .ours && options()!.url == url, "addresses")
expect(ChromeSite.httpbin.proof == "readBack" && ChromeSite.ours.proof == "verified", "words")
for at in ["https://httpbin.org/forms/post", "http://httpbin.org/forms/post", "httpbin.org", "HTTPBIN", "httpbin ", "ours", "", "httpbin\n"] {
    expect(options(at: at) == nil, "address from outside: \(at)")
}
// Each Chrome can look up one name only, and gets no page on its command line.
for (o, host) in [(options()!, "127.0.0.1"), (real, "httpbin.org")] {
    expect(o.arguments.filter { $0.contains("resolver") } == ["--host-resolver-rules=MAP * ~NOTFOUND , EXCLUDE " + host], "names, " + host)
    expect(!o.arguments.contains { $0.contains("forms/post") }, "page, " + host)
}
expect(real.arguments.count == options()!.arguments.count, "other switches")
for (o, size) in [(options()!, "900,600"), (real, "900,700")] {
    expect(o.arguments.filter { $0.hasPrefix("--window-size") } == ["--window-size=" + size], "window " + size)
}
for site in [ChromeSite.ours, .httpbin] {
    let labels = site.fields.map { $0.label } + site.still.map { $0[1] }
    expect(Set(labels).count == labels.count && site.fields.map { $0.box } == [false, false, false, false, true] && site.fields[4].text == "on", "plan of " + site.name)
}
for (role, raw, want) in [("AXCheckBox", 0, ""), ("AXCheckBox", 1, "on"), ("AXRadioButton", 0, ""), ("AXRadioButton", 1, "on"), ("AXRadioButton", nil, nil), ("AXCheckBox", "0", nil),
                          ("AXTimeField", nil, "nothing"), ("AXTimeField", "", "text "), ("AXTimeField", "nothing", "text nothing"), ("AXIncrementor", 0, "number 0"),
                          ("AXTimeField", Date(timeIntervalSince1970: 5), "date 5.0"), ("AXTimeField", [1], nil)] as [(String, Any?, String?)] {
    expect(chromeSeen(role, raw as AnyObject?) == want, "\(role) \(String(describing: raw))")
}
for (states, word) in [("uuuu", "untouched"), ("vvvv", "verified"), ("vvuu", "partial"), ("v?uu", "uncertain"), ("???v", "uncertain")] {
    var r = ChromeReceipt(.ours)
    r.fields = states.map { $0 == "u" ? "untouched" : $0 == "v" ? "verified" : "uncertain" }
    expect(r.setter == word, "\(states) \(r.setter)")
}
expect(Set(chromePlan.map { $0.label }).count == chromePlan.count && chromePlan.allSatisfy { !$0.text.isEmpty && ($0.role == "AXTextArea" || !$0.text.contains("\n")) }, "plan")
// The press comes last, so an unclear one can't leave a text field undone.
expect(chromePlan.map { $0.box } == [false, false, false, false, true] && chromePlan[4].text == "on", "one checkbox, last")
for (raw, state) in [(0, ""), (1, "on"), (false, ""), (true, "on"), (2, "mixed"), (3, nil), (-1, nil), (0.5, nil), ("1", nil), ("", nil), (nil, nil)] as [(Any?, String?)] {
    expect(chromeState(raw as AnyObject?) == state, "checkbox state \(String(describing: raw))")
}
expect(options("fill")?.fill == true && options("probe")?.fill == false, "mode")
for (n, o) in [options("open"), options("fill", "4"), options("fill", "41"), options("fill", "5", "0"), options("fill", "5", "16"),
               options("fill", "5", "1", "4"), options("fill", "5", "1", "31"), options("fill", "5", "1", "5", "none"),
               options(at: "https://example.com/"), options(at: url + "/x"), options(at: "--url"),
               ChromeOptions(["fill", url, "/q", "5", "1", "5", "attribute"], profileOK: { $0 == "/p" }),
               ChromeOptions(["fill", url, "/p", "5", "1", "5"], profileOK: { _ in true })].enumerated() {
    expect(o == nil, "option \(n) accepted")
}
let list = options()!.arguments
for need in ["--user-data-dir=/p", "--use-mock-keychain", "--no-first-run", "--no-default-browser-check"] {
    expect(list.contains(need), "missing " + need)
}
for mode in ["attribute", "switch"] {
    expect(options("fill", "5", "1", "5", mode)!.arguments.contains("--disable-backgrounding-occluded-windows"), "a covered window may go stale, " + mode)
}
expect(list.allSatisfy { $0.hasPrefix("--") && !$0.contains("remote-debugging-port") && !$0.contains(url) }, "a port, or a page Chrome opens itself")
expect(list.suffix(2) == ["--no-startup-window", "--remote-debugging-pipe"], "pipe")
expect(!list.contains("--force-renderer-accessibility") &&
       options("fill", "5", "1", "5", "switch")!.arguments.contains("--force-renderer-accessibility"), "ax switch")
print("policy", rows.count + foreign.count + unseen.count, "bad", bad)
exit(bad == 0 ? 0 : 1)
SWIFT
} > "$dir/a/main.swift"
swiftc -swift-version 5 -o "$dir/a/run" "$dir/a/main.swift"; offline "$dir/a/run"; "$dir/a/run"

{ cat <<'SWIFT'
import Foundation
import CoreGraphics
enum AXError: Int { case success = 0, attributeUnsupported = -25205, noValue = -25212, failure = -25200, invalidUIElement = -25202,
    cannotComplete = -25204, handedOn = -25208 }
final class AXUIElement: NSObject {
    var a: [String: Any], kids: [AXUIElement], pid: Int32 = 7
    init(_ role: String, _ a: [String: Any] = [:], _ kids: [AXUIElement] = []) {
        self.a = a; self.a["AXRole"] = role; self.kids = kids
    }
}
let kAXWindowsAttribute = "AXWindows", kAXChildrenAttribute = "AXChildren", kAXRoleAttribute = "AXRole",
    kAXValueAttribute = "AXValue", kAXEnabledAttribute = "AXEnabled", kAXSubroleAttribute = "AXSubrole",
    kAXTitleAttribute = "AXTitle", kAXDescriptionAttribute = "AXDescription", kAXPlaceholderValueAttribute = "AXPlaceholderValue",
    kAXTitleUIElementAttribute = "AXTitleUIElement", kAXSecureTextFieldSubrole = "AXSecureTextField", kAXStaticTextRole = "AXStaticText"
let WEB_DEPTH = 40, nativeStart: UInt64 = 0, kAXPressAction = "AXPress", kAXFocusedUIElementAttribute = "AXFocusedUIElement", kAXParentAttribute = "AXParent",
    kAXPositionAttribute = "AXPosition", kAXSizeAttribute = "AXSize"
var readsInsideOther = 0
setvbuf(stdout, nil, _IONBF, 0)   // a crash must not swallow what failed before it
func elementBox(_ el: AXUIElement) -> CGRect? { (el.a["box"] as? [Double]).map { CGRect(x: $0[0], y: $0[1], width: $0[2], height: $0[3]) } }
var presses = [String](), pressAnswer = AXError.success, onPress: () -> Void = {}
/// Like Chrome 159: a press toggles the state it reports at once. The page's own line comes later, if at all.
func AXUIElementPerformAction(_ el: AXUIElement, _ action: CFString) -> AXError {
    presses.append("\(el.a["AXTitle"] ?? "?") \(action)")
    onPress()
    guard pressAnswer == .success else { return pressAnswer }
    if action as String == "AXScrollToVisible" { el.a["hidden"] = el.a["stuck"]; return .success }
    if let n = el.a["AXValue"] as? Int { el.a["AXValue"] = 1 - n }
    return .success
}
/// A planned field as our page shows it before anything is filled.
func planned(_ f: ChromeField) -> AXUIElement {
    AXUIElement(f.role, ["AXTitle": f.label, "AXValue": f.box ? 0 : "", "AXEnabled": true, "actions": ["AXPress", "AXShowMenu", "AXScrollToVisible"]])
}
func fixtureRead(_ el: AXUIElement, _ key: String) -> (AXError, Any?) {
    if el.a["trap"] != nil { readsInsideOther += 1 }
    // Of a frame itself only the kind and the address may be asked, and the element above it.
    if el.a["shut"] != nil && !["AXRole", "AXURL", kAXParentAttribute, kAXPositionAttribute, kAXSizeAttribute].contains(key) { readsInsideOther += 1 }
    if let status = el.a["fail " + key] as? AXError { return (status, nil) }
    if key == kAXWindowsAttribute || (key == kAXChildrenAttribute && el.a[key] == nil) { return (.success, el.kids) }
    if key == enhanced, el.a["enable"] as? String == "unreadable" { return (.failure, nil) }
    return el.a[key].map { (.success, $0) } ?? (.attributeUnsupported, nil)
}
func attr(_ el: AXUIElement, _ key: String) -> AnyObject? { fixtureRead(el, key).1 as AnyObject? }
func str(_ el: AXUIElement, _ key: String) -> String? { attr(el, key) as? String }
func AXUIElementGetPid(_ el: AXUIElement, _ pid: inout Int32) -> AXError { pid = el.pid; return .success }
func AXUIElementCopyActionNames(_ el: AXUIElement, _ names: inout CFArray?) -> AXError {
    guard let list = el.a["actions"] as? [String] else { return .failure }
    names = list as CFArray; return .success
}
let kCGWindowBounds = "kCGWindowBounds"
func layer0Windows(pid: Int32) -> [[String: Any]] { [[kCGWindowBounds: ["X": 60.0, "Y": 60.0, "Width": 900.0, "Height": 820.0]]] }
func valueSettable(_ el: AXUIElement) -> Bool { el.a["fixed"] == nil }
func isVisible(_ el: AXUIElement) -> Bool { el.a["hidden"] == nil }
var setValues = 0
let enhanced = "AXEnhancedUserInterface"
var enables = 0
func AXUIElementSetAttributeValue(_ el: AXUIElement, _ key: CFString, _ value: CFTypeRef) -> AXError {
    if key as String == enhanced {
        enables += 1
        let how = el.a["enable"] as? String ?? ""
        if ["handedOn", "plain"].contains(how) || enables == 3 { el.a[enhanced] = true }
        return how == "handedOn" || how == "error" ? .handedOn : .success
    }
    setValues += 1; el.a[key as String] = value as? String; return .success
}
final class Opener { var asked = [String](); func ask(_ page: String) { asked.append(page) } }
struct App { let processIdentifier: Int32 = 7 }
// What the watchdog is told. The real one runs in the third part.
final class Told {
    enum Step { case ask, look, write }
    var steps = [String]()
    func at(_ s: Step) { steps.append("\(s)") }
    func writing(_ i: Int) { steps.append("\(i) after \(setValues) values, \(presses.count) presses") }
}
let watchdog = Told()
SWIFT
policy
echo 'let FORM_LABEL_MAX = 120'
sed -n '/^typealias AXRead/p; /^func isSecure(/,/^}/p; /^func elementText(/,/^}/p; /^func labelSources(/,/^}/p' "$src"
sed -n '/^final class ChromeLook {/,/^}/p' "$src"
cat <<'SWIFT'
final class Reader {
    let options: ChromeOptions
    let app: App? = App()
    var root: AXUIElement?, fields = [AXUIElement](), chosen: [AXUIElement]?, written = Set<Int>()
    var nodes = [[String: Any]](), info = [String: Any]()
    init(_ o: ChromeOptions, _ windows: [AXUIElement]) { options = o; root = AXUIElement("AXApplication", [:], windows) }
    func seconds() -> Double { 1 }
    let opener = Opener()
SWIFT
sed -n '/^    func prepare() {$/,/^    }$/p' "$src"
sed -n '/^    private func mine(/,/^    private func descendants(/{ /^    private func descendants(/!p; }' "$src"
cat <<'SWIFT'
}
let url = "http://127.0.0.1:8123/deskhand/" + String(repeating: "a", count: 32)
let options = ChromeOptions(["fill", url, "/p", "5", "1", "5", "attribute"], profileOK: { _ in true })!
var bad = 0
func expect(_ ok: Bool, _ what: String) { if !ok { bad += 1; print("FAIL", what) } }
func row(_ kids: AXUIElement...) -> AXUIElement { AXUIElement("AXGroup", [:], kids) }
func text(_ value: String) -> AXUIElement { AXUIElement("AXStaticText", ["AXValue": value]) }
// fault: why, planned field; nil: the form can be filled
let form: [String: (String, Int?)?] = ["ok": nil, "omnibox": nil, "settings": nil, "crlf": nil,
    "none": ("noMatch", 1), "label": ("noMatch", 1), "fixed": ("notEligible", 1), "hidden": ("notEligible", 1), "disabled": ("notEligible", 1),
    // A second field with the label counts even if it is hidden, disabled, or of a kind we can't fill.
    "two": ("manyMatches", 1), "twoHidden": ("manyMatches", 1), "twoDisabled": ("manyMatches", 1), "twoBox": ("manyMatches", 1),
    "twoSources": ("manyMatches", 1), "popup": ("wrongKind", 1), "area": ("wrongKind", 1), "one": ("sameField", 1),
    "button": nil, "blank": ("noPage", nil), "dup": ("manyPages", nil)]
let stops: [String: ChromeStop] = ["foreign": .end(.otherPage), "file": .end(.otherPage), "strange": .end(.otherProcess),
    "strangeOther": .end(.otherProcess), "deep": .fail("treeCut"), "many": .fail("treeCut"), "secure": .fail("passwordField"),
    "secureHidden": .fail("passwordField"), "secureInstead": .fail("passwordField"), "frame": .fail("unreadFrame"),
    "frameSame": .fail("unreadFrame"), "frameElsewhere": .end(.otherPage)]
for fault in Array(form.keys) + Array(stops.keys) {
    readsInsideOther = 0; setValues = 0; presses = []
    let inputs = chromePlan.map(planned)
    let email = inputs[1]
    if fault == "secureInstead" { email.a["AXSubrole"] = "AXSecureTextField" }
    if ["fixed", "hidden"].contains(fault) { email.a[fault] = true }
    if fault == "disabled" { email.a["AXEnabled"] = false }
    if fault == "label" { email.a["AXTitle"] = "email" }
    if fault == "popup" { email.a["AXRole"] = "AXPopUpButton" }
    if fault == "area" { email.a["AXRole"] = "AXTextArea" }
    if fault == "one" { inputs[0].a["AXPlaceholderValue"] = "Email"; email.a["AXTitle"] = "Other" }
    if fault == "twoSources" { inputs[2].a["AXPlaceholderValue"] = "Email" }
    let topic = AXUIElement("AXPopUpButton", ["AXTitle": "Topic", "AXValue": "Choose one", "actions": ["AXPress", "AXShowMenu"]])
    var body = inputs.enumerated().filter { fault != "none" || $0.offset != 1 }.map { row($0.element) }
    body += [row(topic), row(AXUIElement("AXButton", ["AXTitle": fault == "button" ? "Email" : "Send", "actions": ["AXPress"]]))]
    let extra = AXUIElement(fault == "twoBox" ? "AXCheckBox" : "AXTextField", ["AXTitle": "Email", "AXValue": "", "AXEnabled": fault != "twoDisabled"])
    if fault == "twoHidden" { extra.a["hidden"] = true }
    if ["two", "twoHidden", "twoDisabled", "twoBox"].contains(fault) { body.append(extra) }
    if fault.hasPrefix("secure") && fault != "secureInstead" {
        body.append(AXUIElement("AXTextField", ["AXTitle": "Password", "AXSubrole": "AXSecureTextField"]))
        if fault == "secureHidden" { body.last!.a["hidden"] = true }
    }
    let lines = chromePlan.map { text($0.start) }
    body += [row(text(chromeRest))] + lines.map { row($0) }
    let trap = AXUIElement("AXTextField", ["trap": true, "AXValue": "private"])
    // A frame inside our page that we don't read could hold a password field.
    if let at = ["frame": "about:srcdoc", "frameSame": url, "frameElsewhere": "https://example.com/a"][fault] { body.append(AXUIElement("AXWebArea", ["AXURL": at, "AXTitle": "private", "shut": true], [trap])) }
    let page = AXUIElement("AXWebArea", ["AXURL": fault == "blank" ? "about:blank" : url], body)
    // Chrome's own address bar is a text field outside the page and must not count, whatever it is called.
    var kids = [AXUIElement("AXToolbar", [:], [AXUIElement("AXTextField", ["AXTitle": fault == "omnibox" ? "Email" : "Address", "AXValue": "127"])]), row(page)]
    if fault == "foreign" { kids.append(AXUIElement("AXWebArea", ["AXURL": URL(string: "https://example.com/a")!], [trap])) }
    if fault == "file" { kids.append(AXUIElement("AXWebArea", ["AXURL": "file:///etc"], [trap])) }
    if fault == "settings" { kids.append(AXUIElement("AXWebArea", ["AXURL": "chrome://settings/"], [trap])) }
    if fault == "strange" { email.pid = 8 }
    if fault == "strangeOther" { trap.pid = 8; kids.insert(trap, at: 0) }
    if fault == "dup" { kids.append(AXUIElement("AXWebArea", ["AXURL": url], [])) }
    // A tree that isn't read to its end can hide a second field or page.
    if fault == "deep" { kids.append((0..<WEB_DEPTH).reduce(AXUIElement("AXGroup")) { inner, _ in AXUIElement("AXGroup", [:], [inner]) }) }
    if fault == "many" { kids += (0..<1500).map { _ in AXUIElement("AXGroup") } }
    let r = Reader(options, [AXUIElement("AXWindow", ["AXTitle": "t"], kids)])
    let v = r.view(record: true)
    expect(v.stop == stops[fault], "\(fault) stop \(String(describing: v.stop))")
    expect(v.unread == 0 && (r.info["unreadAtEnd"] as? [String]) == [], "\(fault) failed reads \(r.info)")
    expect(readsInsideOther == 0, "\(fault) read inside something else")
    guard v.stop == nil, let want = form[fault] else { continue }
    let wrong = v.wrong(0)
    expect(wrong?.why == want?.0 && wrong?.at == want?.1, "\(fault) wrong \(String(describing: wrong))")
    expect(r.nodes.count > 4 && JSONSerialization.isValidJSONObject(["n": r.nodes, "i": r.info]), "\(fault) record")
    if !["ok", "crlf"].contains(fault) { continue }
    let kinds = r.info["controls"] as! [[String: Any]]
    expect(kinds.map { $0["role"] as! String } == ["AXTextField", "AXTextField", "AXTextField", "AXTextArea", "AXCheckBox", "AXPopUpButton"], "kinds")
    guard kinds.count == 6 else { continue }
    expect(kinds[5]["actions"] as? [String] == ["AXPress", "AXShowMenu"] && kinds[5]["settable"] as? Bool == true, "what the drop-down allows")
    expect(presses.isEmpty, "a look pressed")
    for i in 0..<4 {
        watchdog.steps = []
        expect(r.write(i) && setValues == i + 1 && inputs[i].a["AXValue"] as? String == chromePlan[i].text, "write \(i)")
        expect(watchdog.steps == ["write", "\(i) after \(i) values, 0 presses"], "the watchdog wasn't told before write \(i): \(watchdog.steps)")
        expect(!r.write(i) && setValues == i + 1, "second write \(i)")
        // Chrome may give a text area's line ends back as CR LF.
        if fault == "crlf" && i == 3 { inputs[i].a["AXValue"] = "First line\r\nSecond line" }
        expect(r.view(record: false).wrong(i + 1)?.why == "mirrorMismatch", "page didn't notice \(i)")
        lines[i].a["AXValue"] = chromePlan[i].heard
        expect(r.view(record: false).wrong(i + 1) == nil, "filled \(i)")
    }
    expect(presses.isEmpty, "a text field was pressed")
    watchdog.steps = []
    expect(r.write(4) && presses == ["Send me a copy AXPress"] && r.info["press"] as? String == "pressed" && r.info["pressAnswer"] as? Int == 0, "press \(presses)")
    expect(watchdog.steps == ["write", "4 after 4 values, 0 presses"], "the watchdog wasn't told before the press: \(watchdog.steps)")
    expect(!r.write(4) && presses.count == 1 && inputs[4].a["AXValue"] as? Int == 1 && setValues == 4, "second press")
    expect(r.view(record: false).wrong(5)?.why == "mirrorMismatch", "a state the page didn't confirm")
    lines[4].a["AXValue"] = chromePlan[4].heard
    expect(r.view(record: false).wrong(5) == nil, "checkbox filled")
    inputs[4].a["AXValue"] = 0
    expect(r.view(record: false).wrong(5)?.why == "valueMismatch", "the page's line alone")
    inputs[4].a["AXValue"] = 1
    expect(!r.write(5), "no such field")
    expect(topic.a["AXValue"] as? String == "Choose one", "drop-down untouched")
    // Another element with the same label and value is not the field we chose.
    body[0].kids = [AXUIElement("AXTextField", ["AXTitle": "Name", "AXValue": chromePlan[0].text, "AXEnabled": true])]
    expect(r.view(record: false).wrong(5)?.why == "fieldChanged", "replaced field")
}
// What the checkbox must be when it is looked at, and again right when it is pressed: a change in between stops the press.
let boxes: [(String, String?, (AXUIElement) -> Void)] = [
    ("on", "notEmpty", { $0.a["AXValue"] = 1 }), ("mixed", "notEmpty", { $0.a["AXValue"] = 2 }),
    ("no state", "notEmpty", { $0.a["AXValue"] = nil }), ("a text for a state", "notEmpty", { $0.a["AXValue"] = "0" }),
    ("only a menu", "notEligible", { $0.a["actions"] = ["AXShowMenu"] }), ("no actions", "notEligible", { $0.a["actions"] = nil }),
    ("a button", nil, { $0.a["AXRole"] = "AXButton" }), ("a radio button", "wrongKind", { $0.a["AXRole"] = "AXRadioButton" }),
    // Both say they are checkboxes. A toggle button inside a form can send it.
    ("a toggle button", "notEligible", { $0.a["AXSubrole"] = "AXToggleButton" }), ("a switch", "notEligible", { $0.a["AXSubrole"] = "AXSwitch" }),
    ("unread subrole", "unreadable", { $0.a["fail AXSubrole"] = AXError.failure }), ("disabled", "notEligible", { $0.a["AXEnabled"] = false }),
    ("a drop-down", "wrongKind", { $0.a["AXRole"] = "AXPopUpButton" }), ("unread state", "unreadable", { $0.a["fail AXValue"] = AXError.failure }),
]
for (name, why, change) in boxes {
    var g = good()
    change(g.box)
    // A button is no field at all, so its label counts for nothing.
    expect(g.r.view(record: false).wrong(0)?.why == why ?? "noMatch", "\(name), seen")
    g = good()
    _ = g.r.view(record: false)
    for i in 0..<4 { _ = g.r.write(i) }
    _ = g.r.view(record: false)
    presses = []
    change(g.box)
    expect(!g.r.write(4) && presses.isEmpty && g.r.info["press"] as? String == "notPressed", "\(name), at the press: \(presses)")
}
// Another checkbox in its place, seen by the last look, isn't pressed either.
do {
    let g = good()
    _ = g.r.view(record: false)
    for i in 0..<4 { _ = g.r.write(i) }
    g.body.kids[4] = planned(chromePlan[4])
    _ = g.r.view(record: false)
    presses = []
    expect(!g.r.write(4) && presses.isEmpty, "a replaced checkbox was pressed")
}
// Another process's element, and a try that only looks.
do {
    let g = good()
    _ = g.r.view(record: false)
    g.box.pid = 8; presses = []
    expect(!g.r.write(4) && presses.isEmpty, "another process's checkbox was pressed")
    let probe = Reader(ChromeOptions(["probe", url, "/p", "5", "1", "5", "attribute"], profileOK: { _ in true })!, [])
    probe.root = good().r.root
    _ = probe.view(record: false)
    expect(probe.fields.count == 5 && !probe.write(4) && presses.isEmpty, "a probe pressed")
}
// Whatever macOS answers, there is one press and no second one. It is on record before the call, because an error doesn't
// mean that nothing was pressed.
for answer in [AXError.failure, .cannotComplete, .invalidUIElement] {
    let g = good()
    _ = g.r.view(record: false)
    presses = []; pressAnswer = answer
    var before: String?
    onPress = { before = g.r.info["press"] as? String }
    expect(!g.r.write(4) && !g.r.write(4) && presses.count == 1 && g.r.info["press"] as? String == "pressed" && g.r.info["pressAnswer"] as? Int == answer.rawValue, "press answered \(answer): \(presses)")
    expect(before == "pressed", "recorded only after the press")
    pressAnswer = .success; onPress = {}
}
// One read fails, on an otherwise good page. What it hides would refuse the form, or is a line that contradicts it.
// Each must stop the look from passing, and the same page passes when the read works or the thing isn't there.
func good() -> (page: AXUIElement, bar: AXUIElement, body: AXUIElement, email: AXUIElement, box: AXUIElement, line: AXUIElement, r: Reader) {
    let inputs = chromePlan.map(planned)
    let lines = [text(chromeRest)] + chromePlan.map { text($0.start) }
    let body = AXUIElement("AXGroup", [:], inputs + lines)
    let page = AXUIElement("AXWebArea", ["AXURL": url], [body]), bar = AXUIElement("AXToolbar")
    return (page, bar, body, inputs[1], inputs[4], lines[2], Reader(options, [AXUIElement("AXWindow", [:], [bar, page])]))
}
func field(_ a: [String: Any]) -> AXUIElement { AXUIElement("AXTextField", ["AXValue": ""].merging(a) { _, b in b }) }
let secret: [String: Any] = ["AXTitle": "Password", "AXSubrole": "AXSecureTextField"]
typealias Good = (page: AXUIElement, bar: AXUIElement, body: AXUIElement, email: AXUIElement, box: AXUIElement, line: AXUIElement, r: Reader)
// name, the attribute that fails, the element it fails on (put into the page if need be), and what the page is refused for when it can be read
let hides: [(String, String, String?, (Good) -> AXUIElement)] = [
    ("password in a group", "AXChildren", "stop", { let g = row(field(secret)); $0.body.kids.append(g); return g }),
    ("password's kind", "AXSubrole", "stop", { let f = field(secret); $0.body.kids.append(f); return f }),
    ("the kind of something that isn't a field", "AXSubrole", "stop", { let g = AXUIElement("AXGroup", secret); $0.body.kids.append(g); return g }),
    ("second field's role", "AXRole", "manyMatches", { let f = field(["AXTitle": "Email"]); $0.body.kids.append(f); return f }),
    ("second field's title", "AXTitle", "manyMatches", { let f = field(["AXTitle": "Email"]); $0.body.kids.append(f); return f }),
    ("second field's description", "AXDescription", "manyMatches", { let f = field(["AXDescription": "Email"]); $0.body.kids.append(f); return f }),
    ("second field's placeholder", "AXPlaceholderValue", "manyMatches", { let f = field(["AXPlaceholderValue": "Email"]); $0.body.kids.append(f); return f }),
    ("second field's label", "AXTitleUIElement", "manyMatches", { let f = field(["AXTitleUIElement": text("Email")]); $0.body.kids.append(f); return f }),
    ("the label's text", "AXValue", "manyMatches", { let l = text("Email"); $0.body.kids.append(field(["AXTitleUIElement": l])); return l }),
    ("the label's parts", "AXChildren", "manyMatches", { let l = row(text("Email")); $0.body.kids.append(field(["AXTitleUIElement": l])); return l }),
    ("the part's role", "AXRole", "manyMatches", { let l = text("Email"); $0.body.kids.append(field(["AXTitleUIElement": row(l)])); return l }),
    ("a second line", "AXValue", "mirrorMismatch", { let l = text("Email heard: x"); $0.body.kids.append(l); return l }),
    ("a second page", "AXURL", "manyPages", { let p = AXUIElement("AXWebArea", ["AXURL": url]); $0.bar.kids.append(p); return p }),
    ("a page in Chrome's own part", "AXChildren", "manyPages", { $0.bar.kids.append(AXUIElement("AXWebArea", ["AXURL": url])); return $0.bar }),
    ("the field's value", "AXValue", nil, { $0.email }),
    ("the field's line", "AXValue", nil, { $0.line }),
    ("the page's children", "AXChildren", nil, { $0.page }),
    ("the page's role", "AXRole", nil, { $0.page }),
    ("the windows", "AXWindows", nil, { $0.r.root! }),
]
expect(good().r.view(record: false).wrong(0) == nil, "good page")
for (name, key, seen, make) in hides {
    let g = good(), el = make(g)
    let v = g.r.view(record: false)
    expect(v.unread == 0 && (seen == "stop" ? v.stop == .fail("passwordField") : v.stop == nil && v.wrong(0)?.why == seen), "\(name), readable: \(v)")
    for status in [AXError.failure, .cannotComplete, .invalidUIElement] {
        el.a["fail " + key] = status
        let v = g.r.view(record: false)
        expect(v.stop == nil && v.wrong(0)?.why == "unreadable" && v.wrong(0)?.at == nil, "\(name), \(status): \(v)")
        let first = (g.r.info["unread"] as? [String])?.first ?? ""
        expect(first.hasPrefix(key + " error \(status.rawValue)"), "\(name), reported: \(first)")
        expect(JSONSerialization.isValidJSONObject(g.r.info), "\(name), report")
    }
    expect(g.r.info["unreadLooks"] as? Int == 3, "\(name), looks \(g.r.info)")
    el.a["fail " + key] = nil
    let again = g.r.view(record: false)
    expect(again.unread == 0 && (g.r.info["unread"] as? [String]) == [], "\(name), read again")
}
// An attribute that an element doesn't have is no failed read. Every element has a role, and a wrong kind of answer is no answer.
for status in [AXError.noValue, .attributeUnsupported] {
    let g = good()
    for key in ["AXSubrole", "AXDescription", "AXPlaceholderValue", "AXTitleUIElement"] { g.email.a["fail " + key] = status }
    for el in [g.line, g.bar] { el.a["fail AXChildren"] = status }
    let v = g.r.view(record: false)
    expect(v.unread == 0 && v.wrong(0) == nil, "\(status) is an answer: \(v)")
    g.body.a["fail AXRole"] = status
    expect(g.r.view(record: false).wrong(0)?.why == "unreadable", "\(status) for a role")
}
for (key, value) in [("AXRole", 5), ("AXSubrole", 5), ("AXTitle", 5), ("AXDescription", 5), ("AXChildren", "x")] as [(String, Any)] {
    let g = good()
    g.email.a[key] = value
    let v = g.r.view(record: false)
    expect(v.wrong(0)?.why == "unreadable", "\(key) of the wrong kind: \(v)")
}
for (el, key) in [({ $0.line }, "AXValue"), ({ $0.page }, "AXURL")] as [((Good) -> AXUIElement, String)] {
    let g = good()
    el(g).a[key] = 5
    expect(g.r.view(record: false).wrong(0)?.why == "unreadable", "\(key) of the wrong kind")
}
// Another web page still ends the kit although a read failed, and a password field that was seen still refuses.
do {
    let g = good()
    g.line.a["fail AXValue"] = AXError.failure
    g.body.kids.append(field(secret))
    expect(g.r.view(record: false).stop == .fail("passwordField"), "password beside a failed read")
    g.bar.kids.append(AXUIElement("AXWebArea", ["AXURL": "https://example.com/"]))
    expect(g.r.view(record: false).stop == .end(.otherPage), "other page beside a failed read")
}
// A filled field counts as held only in a look without a failed read; the record's own look is kept apart.
do {
    let g = good()
    _ = g.r.view(record: false)
    for i in chromePlan.indices { _ = g.r.write(i); g.body.kids[chromePlan.count + 1 + i].a["AXValue"] = chromePlan[i].heard }
    let v = g.r.view(record: false)
    expect(v.wrong(5) == nil && chromePlan.indices.allSatisfy { v.holds($0) }, "held \(v)")
    g.bar.a["fail AXChildren"] = AXError.failure
    expect(!chromePlan.indices.contains { g.r.view(record: true).holds($0) }, "held in an unread look")
    expect(g.r.info["unread"] as? [String] == [] && g.r.info["unreadAtEnd"] as? [String] == ["AXChildren error -25200, depth 1"]
           && g.r.info["unreadLooks"] == nil, "the record's look apart \(g.r.info)")
}
// Chrome's answer can be an error although it took the value, or a yes although it didn't. Asked again until it is on.
for (how, axSwitch, writes, on) in [("plain", false, 1, true), ("handedOn", false, 1, true), ("error", false, 3, true),
                                    ("ignored", false, 3, true), ("unreadable", false, 1, true), ("plain", true, 0, nil)] as [(String, Bool, Int, Bool?)] {
    let o = ChromeOptions(["probe", url, "/p", "5", "1", "5", axSwitch ? "switch" : "attribute"], profileOK: { _ in true })!
    let r = Reader(o, [])
    r.root!.a["enable"] = how
    r.root!.a[enhanced] = false
    enables = 0
    for _ in 0..<5 { r.prepare() }
    expect(enables == writes && r.info["enabled"] as? Bool == on, "enable \(how) \(axSwitch): \(enables) \(r.info)")
    expect(r.opener.asked == [String](repeating: url, count: 5), "page asked")
}
// The practice form as its own code has it: labels with a colon, boxes and radio buttons beside the one box we press, a time.
let real = ChromeOptions(["fill", "httpbin", "/p", "5", "1", "5", "switch"], profileOK: { _ in true })!
func practice(_ at: Any = "https://httpbin.org/forms/post") -> (all: [AXUIElement], body: AXUIElement, r: Reader) {
    func box(_ role: String, _ name: String) -> AXUIElement { AXUIElement(role, ["AXTitle": name, "AXValue": 0, "AXEnabled": true, "actions": ["AXPress"]]) }
    func input(_ role: String, _ name: String) -> AXUIElement { AXUIElement(role, ["AXTitle": name + ":", "AXValue": "", "AXEnabled": true, "actions": ["AXPress"]]) }
    // One step each: the compiler gives up on a long sum of lists.
    var all: [AXUIElement] = ["Customer name", "Telephone", "E-mail address"].map { input("AXTextField", $0) }
    all += ["Small", "Medium", "Large"].map { box("AXRadioButton", $0) }
    all += ["Bacon", "Extra Cheese", "Onion", "Mushroom"].map { box("AXCheckBox", $0) }
    all.append(AXUIElement("AXTimeField", ["AXTitle": "Preferred delivery time:", "AXValue": "", "AXEnabled": true]))
    all.append(input("AXTextArea", "Delivery instructions"))
    all.append(AXUIElement("AXPopUpButton", ["AXTitle": "Show time picker Preferred delivery time:", "AXValue": "", "AXEnabled": true]))
    for part in ["Hours", "Minutes", "AM/PM"] {
        all.append(AXUIElement("AXIncrementor", ["AXTitle": part + " Preferred delivery time:", "AXPlaceholderValue": "--", "AXValue": 0, "AXEnabled": true]))
    }
    let body = AXUIElement("AXGroup", [:], all + [AXUIElement("AXButton", ["AXTitle": "Submit order", "actions": ["AXPress"]])])
    return (all, body, Reader(real, [AXUIElement("AXWindow", [:], [AXUIElement("AXWebArea", ["AXURL": at], [body])])]))
}
do {
    let g = practice(); presses = []; setValues = 0
    let ready = g.r.view(record: true)
    expect(ready.stop == nil && ready.wrong(0) == nil && ready.others.count == 11 && ready.others.allSatisfy { !$0.usable }, "practice form \(ready)")
    expect((g.r.info["frames"] as? [[String: Double]])?.first?["Height"] == 820 && g.r.info["shown"] as? Int == 1, "the window's real size \(g.r.info)")
    // The rule stays: one planned field that isn't visible, and nothing is filled.
    g.all[11].a["hidden"] = true
    expect(g.r.view(record: false).wrong(0)?.why == "notEligible" && g.r.view(record: false).wrong(0)?.at == 3, "a field below the edge")
    g.all[11].a["hidden"] = nil
    let order = [0, 1, 2, 11, 7]   // where the planned ones stand on the page
    for i in 0..<5 {
        expect(g.r.write(i) && !g.r.write(i), "practice write \(i)")
        expect(g.r.view(record: false).wrong(i + 1, ready.others) == nil, "practice filled \(i)")
    }
    expect(presses == ["Extra Cheese AXPress"] && setValues == 4, "practice presses \(presses)")
    expect(order.dropLast().map { g.all[$0].a["AXValue"] as? String } == ["Cedar Test", "555-0100", "cedar@example.invalid", "First line\nSecond line"], "practice texts")
    // Any other control that changes afterwards, comes or goes.
    for (name, i, key, value) in [("Small", 3, "AXValue", 1), ("Bacon", 6, "AXValue", 1), ("Mushroom", 9, "AXValue", 2), ("the time", 10, "AXValue", "11:00"),
                                  ("a time of an unknown kind", 10, "AXValue", [1]), ("Onion's name", 8, "AXTitle", "Leek"), ("the time's kind", 10, "AXRole", "AXSlider"), ("the hours", 13, "AXValue", 11)] as [(String, Int, String, Any)] {
        let old = g.all[i].a[key]
        g.all[i].a[key] = value
        expect(g.r.view(record: false).wrong(5, ready.others)?.why == "restChanged", name)
        g.all[i].a[key] = old
    }
    g.all[6].a["fail AXValue"] = AXError.failure
    expect(g.r.view(record: false).wrong(5, ready.others)?.why == "unreadable", "Bacon unread")
    g.all[6].a["fail AXValue"] = nil
    let hidden = AXUIElement("AXCheckBox", ["AXTitle": "News", "AXValue": 0, "hidden": true])
    g.body.kids.append(hidden)
    expect(g.r.view(record: false).wrong(5, ready.others)?.why == "restChanged", "a new hidden box")
    g.body.kids.removeLast()
    g.body.kids.append(field(secret))
    expect(g.r.view(record: false).stop == .fail("passwordField"), "a password on the practice form")
    g.body.kids.removeLast()
    readsInsideOther = 0
    g.body.kids.append(AXUIElement("AXWebArea", ["AXURL": "https://httpbin.org/forms/post", "shut": true], [AXUIElement("AXTextField", ["trap": true])]))
    expect(g.r.view(record: false).stop == .fail("unreadFrame") && readsInsideOther == 0, "the practice form in itself")
    g.body.kids.removeLast()
    expect(g.r.view(record: false).wrong(5, ready.others) == nil, "practice form as before")
}
for at in ["http://httpbin.org/forms/post", "https://httpbin.org/post", "https://httpbin.org/forms/post?x", "https://httpbin.org.example.com/forms/post", url, "chrome-error://chromewebdata/"] {
    expect(practice(at).r.view(record: false).stop == .end(.otherPage), "practice form at \(at)")
}
// The site's page is no page for our own plan, and the other way round.
expect(good().r.options.site == .ours && Reader(options, [AXUIElement("AXWindow", [:], [AXUIElement("AXWebArea", ["AXURL": real.url])])]).view(record: false).stop == .end(.otherPage), "a real page on our own plan")
// A page nobody knew before, from a plan: a password field, a ticked box, and two planned fields below the window's edge.
do {
    let data = try! JSONSerialization.data(withJSONObject: ["url": "https://example.com/form", "fields": [["label": "First name", "kind": "line", "text": "Cedar"],
        ["label": "Notes", "kind": "lines", "text": "One\nTwo"], ["label": "I agree", "kind": "tick", "text": "on"]]])
    func reader(_ mode: String, _ kids: [AXUIElement], _ at: String = "https://example.com/form") -> Reader {
        let o = ChromeOptions([mode, "/r/plan-1.json", "/p", "5", "1", "5", "switch"], profileOK: { _ in true }, load: { _ in data })!
        return Reader(o, [AXUIElement("AXWindow", [:], [AXUIElement("AXWebArea", ["AXURL": at], kids)])])
    }
    let on = ["AXPress", "AXScrollToVisible"]
    let first = field(["AXTitle": "First name:", "AXEnabled": true]), notes = AXUIElement("AXTextArea", ["AXTitle": "Notes", "AXValue": "", "AXEnabled": true, "hidden": true])
    let agree = AXUIElement("AXCheckBox", ["AXTitle": "I agree *", "AXValue": 0, "AXEnabled": true, "actions": on, "hidden": true])
    let news = AXUIElement("AXCheckBox", ["AXTitle": "News", "AXValue": 1, "AXEnabled": true, "actions": on])
    let hush = field(secret.merging(["AXValue": "hunter2", "AXEnabled": true]) { a, _ in a })
    let kids = [first, news, hush, notes, field(["AXTitle": "Search"]), field(["AXTitle": "Search"]), agree]
    let r = reader("fill", kids)
    presses = []; setValues = 0
    let ready = r.view(record: true)
    expect(ready.stop == nil && ready.wrong(0) == nil && ready.found.map { $0.shown } == [true, false, false], "plan's page \(ready)")
    expect(ready.others.map { $0.value } == ["on", "password", "text ", "text "], "what a plan leaves alone \(ready.others)")
    let said = "\(r.nodes) \(r.info) \(ready)"
    expect(!said.contains("hunter2") && (r.info["controls"] as! [[String: Any]]).map { $0["secure"] as! Bool } == [false, false, true, false, false, false, false], "a password was read")
    expect(r.write(0) && !r.show(0) && presses.isEmpty, "scrolled to a field that is written")
    expect(r.show(1) && presses == ["Notes AXScrollToVisible"] && r.view(record: false).found[1].shown && r.write(1), "scroll \(presses)")
    expect(r.show(2) && agree.a["AXValue"] as? Int == 0 && r.view(record: false).wrong(2, ready.others) == nil && r.write(2), "box \(presses)")
    expect(presses == ["Notes AXScrollToVisible", "I agree * AXScrollToVisible", "I agree * AXPress"] && setValues == 2 && r.info["scrolls"] as? [Int] == [0, 0], "all actions \(presses)")
    expect(r.view(record: false).wrong(3, ready.others) == nil && !r.show(3) && !r.show(-1), "plan filled")
    news.a["AXValue"] = 0
    let after = r.view(record: false)
    expect(after.wrong(3, ready.others)?.why == "restChanged" && after.moved(ready.others) == "News", "an unticked box")
    news.a["AXValue"] = 1
    // A field from another process, one that was swapped, and a look: no scrolling.
    first.a["AXValue"] = ""; notes.a["AXValue"] = ""; agree.a["AXValue"] = 0; presses = []
    let s = reader("fill", kids); _ = s.view(record: false); notes.pid = 8
    expect(!s.show(1) && presses.isEmpty, "scrolled in another process"); notes.pid = 7
    let look = reader("probe", kids); _ = look.view(record: false)
    expect(!look.show(1) && !look.write(1) && presses.isEmpty, "a look scrolled")
    let own = good().r; _ = own.view(record: false)
    expect(!own.show(1) && presses.isEmpty, "a fixed form scrolled")
    // Whether a field is a password field can't be read: what it holds isn't either, and the look doesn't pass.
    for key in ["AXSubrole", "AXRole"] {
        for status in [AXError.failure, .cannotComplete] {
            hush.a["fail " + key] = status
            let u = reader("fill", kids), v = u.view(record: true)
            expect(v.wrong(0)?.why == "unreadable" && !"\(u.nodes) \(u.info) \(v)".contains("hunter2"), "\(key) \(status): a password was read")
            if key == "AXSubrole" { expect((u.info["controls"] as! [[String: Any]])[2]["secure"] as? Bool == true, "an unread kind is no password") }
        }
        hush.a["fail " + key] = nil
    }
    // What is planned must still be there once, of the right kind and no password field, whatever it is called.
    for (name, change, why) in [("a second First name", { kids[4].a["AXTitle"] = "First name" }, "manyMatches"), ("a password field called Notes", { notes.a["AXRole"] = "AXTextArea"; notes.a["AXSubrole"] = "AXSecureTextField" }, "notEligible"),
                                ("locked", { first.a["AXEnabled"] = false }, "notEligible")] as [(String, () -> Void, String)] {
        let old = kids.map { $0.a }
        change()
        expect(reader("fill", kids).view(record: false).wrong(0)?.why == why, name)
        for (kid, a) in zip(kids, old) { kid.a = a }
    }
    // Frames are never read, whatever address they have, and don't refuse the form. Only their host is told.
    let far = [0.0, 900, 300, 200], spot = [0.0, 100, 200, 20]
    func frame(_ at: String = "https://maps.example.net/private?private", _ box: [Double]? = [0.0, 900, 300, 200]) -> (el: AXUIElement, trap: AXUIElement, around: AXUIElement) {
        let trap = AXUIElement("AXTextField", ["trap": true, "AXTitle": "Notes", "AXValue": "private"])
        let el = AXUIElement("AXWebArea", ["AXURL": at, "AXTitle": "private", "shut": true], [trap])
        el.a["box"] = box
        return (el, trap, AXUIElement("AXGroup", ["box": far], [el]))
    }
    for kid in [first, notes, agree] { kid.a["box"] = spot }
    for (at, host) in [("https://maps.example.net/private?private", "maps.example.net"), ("chrome-error://chromewebdata/", "unknown"), ("about:blank", "unknown"), ("", "unknown"),
                       ("https://example.com/form", "example.com"), ("https://example.com/private", "example.com")] {
        let f = frame(at); readsInsideOther = 0
        let r = reader("fill", kids + [f.around]), v = r.view(record: true)
        expect(v.stop == nil && v.wrong(0) == nil && v.ours == 1 && v.found.count == 3 && v.frames.map { $0.host } == [host] && !v.covered(0), "frame at \(at): \(v)")
        expect(readsInsideOther == 0 && !"\(r.nodes) \(r.info) \(v)".contains("private") && JSONSerialization.isValidJSONObject(["n": r.nodes, "i": r.info]), "read in the frame at \(at), \(readsInsideOther)")
        let row = r.nodes.first { $0["frame"] as? Bool == true } ?? [:]
        expect(row["box"] as? [Int] == [0, 900, 300, 200] && (row["above"] as? [[String: Any]])?.map { $0["role"] as? String } == ["AXGroup", "AXWebArea", "AXWindow"], "the record of a frame \(row)")
        expect((r.info["controls"] as! [[String: Any]])[0]["box"] as? [Int] == [0, 100, 200, 20], "a control's place beside a frame")
        let covers = r.info["covers"] as? [[String: Any]] ?? []
        expect(covers.map { $0["label"] as? String } == ["First name", "Notes", "I agree"] && covers.allSatisfy { $0["stops"] as? Bool == false && $0["frames"] as? [[String: Bool]] == [["box": false, "around": false]] }, "what the rule says \(covers)")
    }
    expect({ let r = reader("probe", kids); _ = r.view(record: true); return r.info["focus"] == nil && (r.info["controls"] as! [[String: Any]])[0]["box"] == nil }(), "more is asked although there is no frame")
    // A label that only a frame has isn't on the page.
    expect(reader("fill", kids.filter { $0 !== notes } + [frame().around]).view(record: false).wrong(0)?.why == "noMatch", "a field in a frame")
    // Either box counts, and one that can't be read.
    for (name, change) in [("the frame's own box", { $0.el.a["box"] = spot }), ("the box around it", { $0.around.a["box"] = spot }), ("an unread box", { $0.el.a["box"] = nil }), ("an unread box around it", { $0.around.a["box"] = nil })] as [(String, ((el: AXUIElement, trap: AXUIElement, around: AXUIElement)) -> Void)] {
        let f = frame()
        change(f)
        let r = reader("fill", kids + [f.around]), v = r.view(record: false)
        expect(v.stop == nil && v.wrong(0) == nil && v.covered(0) && v.covered(2), name)
        // The record has the raw facts: both boxes or what the reads answered, and which of the two would stop the fill.
        f.el.a["fail AXSize"] = AXError.cannotComplete
        _ = r.view(record: true)
        let row = r.nodes.first { $0["frame"] as? Bool == true }!, own = name.hasPrefix("the frame's") || name == "an unread box", say = (r.info["covers"] as! [[String: Any]])[0]
        expect(say["stops"] as? Bool == true && say["frames"] as? [[String: Bool]] == [["box": own, "around": !own]], "\(name), said \(say)")
        expect(name != "an unread box" || row["box"] as? [String] == ["AXPosition -25205", "AXSize -25204"], "\(name), codes \(row)")
        expect(name != "an unread box around it" || (row["above"] as! [[String: Any]])[0]["box"] as? [String] == ["AXPosition -25205", "AXSize -25205"], "\(name), codes \(row)")
    }
    do {
        let f = frame(), r = reader("fill", kids + [f.around])
        first.a["box"] = nil
        let v = r.view(record: false)
        expect(v.covered(0) && !v.covered(1), "a field without a box")
        first.a["box"] = spot
    }
    // The focus: in a frame it stops the try, anywhere else or nowhere it doesn't, and unread the look doesn't pass.
    for (name, how, said, stop, why) in [("in a frame", { $0.a[kAXFocusedUIElementAttribute] = $1.trap }, "frame", .fail("frameFocus"), nil), ("on the frame itself", { $0.a[kAXFocusedUIElementAttribute] = $1.el }, "frame", .fail("frameFocus"), nil),
                                         ("nowhere", { _, _ in }, "nothing", nil, nil), ("no value", { r, _ in r.a["fail AXFocusedUIElement"] = AXError.noValue }, "nothing", nil, nil),
                                         ("on a field", { r, _ in first.a[kAXParentAttribute] = r.kids[0].kids[0]; r.a[kAXFocusedUIElementAttribute] = first }, "page", nil, nil), ("on the page", { r, _ in r.a[kAXFocusedUIElementAttribute] = r.kids[0].kids[0] }, "page", nil, nil),
                                         ("on the window", { r, _ in r.kids[0].a[kAXParentAttribute] = r; r.a[kAXFocusedUIElementAttribute] = r.kids[0] }, "outside", nil, nil), ("on something loose", { r, _ in r.a[kAXFocusedUIElementAttribute] = AXUIElement("AXGroup") }, "outside", nil, nil),
                                         ("unread", { r, _ in r.a["fail AXFocusedUIElement"] = AXError.cannotComplete }, "unread", nil, "unreadable"),
                                         ("on something with an unread parent", { r, _ in let el = AXUIElement("AXGroup", ["fail AXParent": AXError.failure]); r.a[kAXFocusedUIElementAttribute] = el }, "unread", nil, "unreadable"),
                                         ("in a ring", { r, _ in let el = AXUIElement("AXGroup"); el.a[kAXParentAttribute] = el; r.a[kAXFocusedUIElementAttribute] = el }, "unread", nil, "unreadable")]
            as [(String, (AXUIElement, (el: AXUIElement, trap: AXUIElement, around: AXUIElement)) -> Void, String, ChromeStop?, String?)] {
        let f = frame(), r = reader("probe", kids + [f.around])
        f.trap.a[kAXParentAttribute] = AXUIElement("AXGroup", ["trap": true, kAXParentAttribute: f.el])
        how(r.root!, f)
        let v = r.view(record: false)
        let code = ["nowhere": -25205, "no value": -25212, "unread": -25204][name] ?? 0
        expect(r.info["focusAnswer"] as? Int == code && r.info["focusFrame"] as? Int == (said == "frame" ? 0 : nil), "focus \(name), said: \(r.info)")
        expect(v.stop == stop && v.wrong(0)?.why == why && r.info["focus"] as? String == said && !"\(r.info)".contains("private"), "focus \(name): \(r.info) \(v)")
        if case .some(let el as AXUIElement) = r.root!.a[kAXFocusedUIElementAttribute], el !== first { el.a[kAXParentAttribute] = nil }   // no ring is left behind
    }
    // Where a frame lies in the form is told by the page's order. The search finds it later than the fields: it is deeper down.
    let send = AXUIElement("AXButton", ["AXTitle": "Send"])
    for (name, list, want) in [("between two fields", [first, row(row(frame().around)), notes, agree, send], true), ("after the last field", [first, notes, agree, row(row(frame().around))], false),
                               ("between the last field and Send", [first, notes, agree, frame().around, row(row(send))], true), ("after Send", [first, notes, agree, send, frame().around], false),
                               ("before all", [frame().around, first, notes, agree, send], false), ("alone", [frame().around], true), ("alone with a button", [send, frame().around], true)] as [(String, [AXUIElement], Bool)] {
        let v = reader("fill", list).view(record: false)
        expect(v.incomplete == want && v.frames.count == 1, "a frame \(name)")
    }
    for at in ["https://example.com/form/", "https://example.com/other", "http://example.com/form", "https://httpbin.org/forms/post"] {
        expect(reader("fill", kids, at).view(record: false).stop == .end(.otherPage), "plan at \(at)")
    }
    let many = (0..<3900).map { _ in AXUIElement("AXGroup") }
    expect(reader("fill", kids + many).view(record: false).stop == nil && reader("fill", kids + many + many).view(record: false).stop == .fail("treeCut"), "a long page")
}
print("tree bad", bad)
exit(bad == 0 ? 0 : 1)
SWIFT
} > "$dir/b/main.swift"
swiftc -swift-version 5 -o "$dir/b/run" "$dir/b/main.swift"; offline "$dir/b/run"; "$dir/b/run"

# A windowless app of our own that speaks Chrome's pipe: JSON messages ended by a
# zero byte, in on 3, out on 4. Files beside the bundle choose what goes wrong.
# Not called Stand: other tests refuse to run while something of that name does.
id=local.synthetics.deskhand4.standin$$
app="$dir/Standin.app"
mkdir -p "$app/Contents/MacOS" "$app/Contents/Helpers"
cat > "$app/Contents/Info.plist" <<X
<?xml version="1.0" encoding="UTF-8"?><plist version="1.0"><dict><key>CFBundleExecutable</key><string>Standin</string>
<key>CFBundleIdentifier</key><string>$id</string><key>CFBundlePackageType</key><string>APPL</string>
<key>LSUIElement</key><true/></dict></plist>
X
cat > "$dir/standin.swift" <<'SWIFT'
import AppKit
let handed = (0..<256).filter { fcntl(Int32($0), F_GETFD) != -1 }   // before AppKit opens its own
var action = sigaction(); sigaction(SIGPIPE, nil, &action)
let side = Bundle.main.bundlePath + "/../"
var term: DispatchSourceSignal?
func has(_ name: String) -> Bool { FileManager.default.fileExists(atPath: side + name) }
func put(_ name: String, _ text: String) { try! text.write(toFile: side + name, atomically: true, encoding: .utf8) }
func start(_ path: String, _ arguments: [String]) -> Process {
    let p = Process(); p.executableURL = URL(fileURLWithPath: path); p.arguments = arguments; try! p.run(); return p
}
if CommandLine.arguments.contains("--remote-debugging-pipe") {
    typealias Get = @convention(c) (pid_t) -> pid_t
    let owner = unsafeBitCast(dlsym(UnsafeMutableRawPointer(bitPattern: -2), "responsibility_get_pid_responsible_for_pid")!, to: Get.self)
    put("handed", "\(handed) \(owner(getpid()) == getpid() ? "itself" : "other") "
        + "\(action.__sigaction_u.__sa_handler == nil ? "default" : "ignored") \(FileManager.default.currentDirectoryPath) "
        + ProcessInfo.processInfo.environment.keys.filter { $0 != "__CF_USER_TEXT_ENCODING" }.sorted().joined(separator: ","))
    signal(SIGPIPE, SIG_IGN)   // answering a helper that was just killed must not end us: only the closed pipe may
    put("pid", "\(getpid())")
    if has("early") { exit(3) }
    let child = start("/bin/sleep", ["120"])   // longer than every wait of the helper together
    put("child", "\(child.processIdentifier)")
    func handler() {
        let profile = CommandLine.arguments.first { $0.hasPrefix("--user-data-dir=") }!.dropFirst(16)
        start(Bundle.main.bundlePath + "/Contents/Helpers/crash_handler", ["--database=\(profile)/Crashpad", "\(getpid())", side]).waitUntilExit()
    }
    if has("handler") { handler() }
    func leave() -> Never {
        if has("lateHandler") { handler() }   // after the helper made its list
        if has("lateChild") {   // like the updater: not in our bundle, and doesn't name the profile
            put("child", "\(start("/bin/sleep", ["120"]).processIdentifier)")
            kill(child.processIdentifier, SIGKILL); child.waitUntilExit()
            sleep(2); exit(0)
        }
        if has("takes") { _ = start("/bin/sh", ["-c", "(sleep 0.6; kill $(cat '\(side)takes')) & exit 0"]) }
        if !has("orphan") { kill(child.processIdentifier, SIGKILL); child.waitUntilExit() }
        exit(0)
    }
    if has("crash") { DispatchQueue.main.asyncAfter(deadline: .now() + 2) { _exit(9) } }
    if has("listen") {
        let s = socket(AF_INET, SOCK_STREAM, 0); var at = sockaddr_in()
        at.sin_family = sa_family_t(AF_INET); at.sin_addr.s_addr = inet_addr("127.0.0.1")
        _ = withUnsafePointer(to: &at) { $0.withMemoryRebound(to: sockaddr.self, capacity: 1) { bind(s, $0, socklen_t(MemoryLayout<sockaddr_in>.size)) } }
        listen(s, 1)
    }
    signal(SIGTERM, SIG_IGN)
    term = DispatchSource.makeSignalSource(signal: SIGTERM, queue: .global())
    term!.setEventHandler { put("signalled", ""); if !has("stubborn") { leave() } }
    term!.resume()
    var asked = [String](), counted = 0
    func say(_ row: [String: Any]) {
        let data = try! JSONSerialization.data(withJSONObject: row) + [0], half = data.count / 2
        // In two parts: a message may arrive split.
        for part in [data[..<half], data[half...]] { Data(part).withUnsafeBytes { _ = write(4, $0.baseAddress!, $0.count) }; usleep(2000) }
    }
    func answer(_ m: [String: Any]) {
        let id = m["id"] as! Int, name = m["method"] as! String, p = m["params"] as! [String: Any]
        if name == "Target.getTargets" {
            // "pages" holds a number, or what goes wrong instead. Every question is counted.
            let word = (try? String(contentsOfFile: side + "pages", encoding: .utf8))?.trimmingCharacters(in: .whitespacesAndNewlines) ?? "mute"
            counted += 1; put("counted", "\(counted)")
            if word == "mute" { return }
            if word == "late" { usleep(3_000_000) }   // a true "none", but later than the helper waits
            let none = [["type": "other"], ["type": "service_worker"]]
            say(["id": id, "result": ["targetInfos": Int(word).map { none + (0..<$0).map { _ in ["type": "page"] } } ?? none]].merging(word == "error" ? ["error": ["code": -32000]] : [:]) { a, _ in a })
            return
        }
        asked.append("\(name) \(p["url"] as? String ?? "-") \(p["newWindow"] as? Bool ?? false) \(p["background"] as? Bool ?? false)")
        put("asked", asked.joined(separator: "\n"))
        if name == "Browser.close" { if !has("deaf") { leave() }; return }
        if name == "Browser.getVersion" && has("mute") { return }
        say(["method": "Target.targetCreated", "params": [:]])   // real Chrome also sends events between answers
        say(name == "Target.createTarget" && has("refuse") ? ["id": id, "error": ["code": -32000]] : ["id": id, "result": [:]])
    }
    Thread.detachNewThread {
        var held = Data(), part = [UInt8](repeating: 0, count: 4096)
        while true {
            let n = read(3, &part, part.count)
            if n <= 0 { break }
            held.append(contentsOf: part[0..<n])
            while let end = held.firstIndex(of: 0) {
                answer(try! JSONSerialization.jsonObject(with: Data(held[held.startIndex..<end])) as! [String: Any])
                held = Data(held[(end + 1)...])
            }
        }
        if !has("staysOpen") { leave() }
    }
}
DispatchQueue.main.asyncAfter(deadline: .now() + 90) { exit(0) }
NSApplication.shared.run()
SWIFT
swiftc -swift-version 5 -o "$app/Contents/MacOS/Standin" "$dir/standin.swift"
# The crash handler detaches from Chrome and ends a moment after it.
cat > "$dir/handler.c" <<'C'
#include <arpa/inet.h>
#include <signal.h>
#include <stdio.h>
#include <stdlib.h>
#include <sys/socket.h>
#include <unistd.h>
static int has(const char *side, const char *name) { char p[2048]; snprintf(p, sizeof p, "%s%s", side, name); return access(p, F_OK) == 0; }
int main(int n, char **a) {
    if (fork()) _exit(0);
    setsid();
    char p[2048]; snprintf(p, sizeof p, "%shandler-pid", a[3]);
    FILE *f = fopen(p, "w"); if (!f) return 1;
    fprintf(f, "%d", getpid()); fclose(f);
    if (has(a[3], "handlerListens")) {
        struct sockaddr_in at = {.sin_family = AF_INET, .sin_addr.s_addr = inet_addr("127.0.0.1")};
        int s = socket(AF_INET, SOCK_STREAM, 0);
        bind(s, (struct sockaddr *)&at, sizeof at); listen(s, 1);
    }
    int stays = has(a[3], "handlerStays"), slow = has(a[3], "handlerSlow");
    for (int i = 0; i < 900 && kill(atoi(a[2]), 0) == 0; i++) usleep(100000);
    usleep(stays ? 40000000 : slow ? 8000000 : 500000);
    return 0;
}
C
cc -o "$app/Contents/Helpers/crash_handler" "$dir/handler.c"
# Stands for macOS's answer about Accessibility: yes (10) for a program that belongs to
# another process, no (11) for one that is its own. It asks macOS only whose it is.
cat > "$dir/who.c" <<'C'
#include <signal.h>
#include <stdio.h>
#include <string.h>
#include <unistd.h>
extern pid_t responsibility_get_pid_responsible_for_pid(pid_t);
int main(int n, char **a) {
    char p[2048], word[32] = "";
    snprintf(p, sizeof p, "%s-says", a[0]);
    FILE *f = fopen(p, "r");
    if (f) { fscanf(f, "%31s", word); fclose(f); }
    int own = responsibility_get_pid_responsible_for_pid(getpid()) == getpid();
    if (!strcmp(word, "yes")) return 10;
    if (!strcmp(word, "no")) return 11;
    if (!strcmp(word, "swapped")) return own ? 10 : 11;
    if (!strcmp(word, "odd") && own) return 1;
    if (!strcmp(word, "hangs")) sleep(60);
    if (!strcmp(word, "dies")) kill(getpid(), SIGKILL);
    return own ? 11 : 10;
}
C
cc -o "$dir/who" "$dir/who.c"
for x in "$app/Contents/MacOS/Standin" "$app/Contents/Helpers/crash_handler" "$dir/who"; do offline "$x"; done
codesign --force --sign - "$app/Contents/Helpers/crash_handler" 2>/dev/null
codesign --force --sign - "$app" 2>/dev/null
{ cat <<'SWIFT'
import AppKit
import ApplicationServices
import Darwin
let parentID = "local.none", viewerID = "local.none2"
func ticks() -> UInt64 { DispatchTime.now().uptimeNanoseconds }
let nativeStart = ticks()
func valueQuiet() -> Bool { true }
var team = ""
// The main thread stops here, holding the lock that every print needs.
func stick() -> Never { flockfile(stdout); while true { sleep(1) } }
var conts = 0
func verifiedHash(_ path: String, _ id: String, _ pid: pid_t, team: String) -> Data? {
    if CommandLine.arguments[1] == (pid == 0 ? "stuck-before" : "stuck-suspended") { stick() }
    if ["wrongCode", "spare-chrome"].contains(CommandLine.arguments[1]) && pid != 0 { return Data([2]) }
    return CommandLine.arguments[1] == "badDisk" ? nil : Data([1])
}
let WEB_DEPTH = 40
// No real accessibility call may be made here: this unsigned binary isn't
// trusted, so macOS would show a permission question. The fake element type
// makes any call that isn't replaced a compile error.
final class AXUIElement {}
// Failures no stand-in can cause: the question can't be resumed, or can't be waited for, or a killed child doesn't end.
// The first SIGKILL is for the control's child, later ones for a question that hangs or for a refused Chrome.
var kills = 0
func kill(_ pid: pid_t, _ sig: Int32) -> Int32 {
    if sig == SIGKILL {
        kills += 1
        let what = CommandLine.arguments[1]
        if what == "late-control" && kills == 1 {
            DispatchQueue.global().asyncAfter(deadline: .now() + 2) { _ = Darwin.kill(pid, SIGKILL) }
            return 0
        }
        if what == "spare-control" ? kills == 1 : ["spare-trust", "spare-chrome"].contains(what) && kills > 1 {
            // Written down, so the test can end it.
            let path = (CommandLine.arguments[2] as NSString).deletingLastPathComponent + "/spared"
            let old = (try? String(contentsOfFile: path, encoding: .utf8)) ?? ""
            try! (old + "\(pid)\n").write(toFile: path, atomically: true, encoding: .utf8)
            return 0
        }
    }
    if CommandLine.arguments[1] == "trust-stuck" && sig == SIGCONT { errno = EPERM; return -1 }
    if sig == SIGCONT {
        conts += 1   // two questions, then Chrome
        if CommandLine.arguments[1] == "stuck-resume" && conts == 3 { _ = Darwin.kill(pid, sig); stick() }
    }
    return Darwin.kill(pid, sig)
}
func waitpid(_ pid: pid_t, _ status: UnsafeMutablePointer<Int32>?, _ options: Int32) -> pid_t {
    if CommandLine.arguments[1] == "trust-lost" && options == WNOHANG { errno = ECHILD; return -1 }
    return Darwin.waitpid(pid, status, options)
}
func AXUIElementSetMessagingTimeout(_ el: AXUIElement, _ s: Float) -> AXError { .success }
func AXUIElementSetAttributeValue(_ el: AXUIElement, _ key: CFString, _ value: CFTypeRef) -> AXError { .success }
func AXUIElementGetPid(_ el: AXUIElement, _ pid: inout pid_t) -> AXError { .failure }
func AXUIElementCopyActionNames(_ el: AXUIElement, _ names: inout CFArray?) -> AXError { .failure }
let kAXPressAction = "AXPress"
func AXUIElementPerformAction(_ el: AXUIElement, _ action: CFString) -> AXError { .failure }
func fixtureRead(_ el: AXUIElement, _ key: String) -> (AXError, Any?) {
    if ["stuck-running", "stuck-stays"].contains(CommandLine.arguments[1]) { stick() }
    if key == kAXWindowsAttribute, let n = number("seen") { return (.success, (0..<n).map { _ in AXUIElement() }) }
    return (.noValue, nil)
}
func attr(_ el: AXUIElement, _ key: String) -> AnyObject? { nil }
func valueSettable(_ el: AXUIElement) -> Bool { false }
SWIFT
sed -n '/^func layer0Windows(/,/^}/p' "$src"
echo 'typealias AXRead = (AXUIElement, String) -> AnyObject?; func labelSources(_ el: AXUIElement, _ read: AXRead = attr) -> [String: String] { [:] }; func isSecure(_ el: AXUIElement, _ read: AXRead = attr) -> Bool { true }; func isVisible(_ el: AXUIElement) -> Bool { false }; func elementBox(_ el: AXUIElement) -> CGRect? { nil }; func str(_ el: AXUIElement, _ key: String) -> String? { nil }'
# A stand-in for the front app: the real one may change while tests run.
echo 'final class ExternalFront { func same() -> Bool? { true } }'
cat <<X
let standID = "$id"
X
cat <<'SWIFT'
/// The number in a file beside the profile, or nil.
func number(_ name: String) -> Int? {
    (try? String(contentsOfFile: (CommandLine.arguments[2] as NSString).deletingLastPathComponent + "/" + name, encoding: .utf8)).flatMap { Int($0.trimmingCharacters(in: .whitespacesAndNewlines)) }
}
/// All windows, as the window server would list them: always one of somebody else's, a small one of ours and one that ours never showed.
/// The others are on the screen unless there is a file "away".
func standAll() -> [[String: Any]]? {
    guard let n = number("drawn"), let pid = number("pid") else { return nil }
    func one(_ id: Int, _ pid: Int, _ wide: Double, _ layer: Int = 0, on: Bool = true) -> [String: Any] {
        var row: [String: Any] = ["kCGWindowNumber": id, "kCGWindowOwnerPID": pid, "kCGWindowLayer": layer, "kCGWindowBounds": ["Width": wide, "Height": wide]]
        if on { row["kCGWindowIsOnscreen"] = true }   // as in the real list: left out if it isn't
        return row
    }
    let on = number("away") == nil
    return [one(1, 1, 500), one(2, pid, 20), one(3, pid, 500, 25), one(4, pid, 500, on: false)] + (0..<n).map { one(100 + $0, pid, 500, on: on) }
}
// Never the real window list: a real question may be open while tests run.
func standWindows() -> [[String: Any]]? {
    let what = CommandLine.arguments[1]
    if what.hasSuffix("Later") && NSRunningApplication.runningApplications(withBundleIdentifier: standID).isEmpty { return [] }
    if what.hasPrefix("nolist") { return nil }
    return what.hasPrefix("prompt") ? [["kCGWindowOwnerName": "universalAccessAuthWarn", "kCGWindowNumber": 5]] : []
}
SWIFT
policy
sed -n '/^\/\/ END chrome policy/,/^func runChrome(/{ /^func runChrome(/!p; }' "$src" |
    sed -e "s#\"/Applications/Google Chrome.app\"#\"$app\"#" -e "s#\"com.google.Chrome\"#\"$id\"#" -e 's#MacOS/Google Chrome#MacOS/Standin#' \
        -e "s#\"/usr/bin/osascript\"#\"$dir/who\"#" -e 's#AXUIElementCreateApplication(pid)#AXUIElement()#' \
        -e 's#CGWindowListCopyWindowInfo(\[.optionOnScreenOnly\], kCGNullWindowID)#standWindows()#' \
        -e 's#CGWindowListCopyWindowInfo(\[.optionAll\], kCGNullWindowID)#standAll()#'
cat <<'SWIFT'
let fault = CommandLine.arguments[1]
let profile = CommandLine.arguments[2]
alarm(90)   // a try that hangs prints nothing and fails its case
guard let o = ChromeOptions(["probe", "http://127.0.0.1:8123/deskhand/" + String(repeating: "a", count: 32),
                             profile, "5", "1", "10", "attribute"], profileOK: chromeProfile) else { print("options"); exit(3) }
// Left open on purpose: nothing but 0-4 may reach Chrome.
precondition(fcntl(1, F_DUPFD, 40) >= 40)
signal(SIGPIPE, SIG_IGN)   // and Chrome must not inherit what we ignore
private let a = ChromeApp(o)
// Every other case runs under the real limit, so a normal try that takes long must get through.
// As in the real program, the third argument says which site.
watchdog.start("probe", limit: fault.hasPrefix("stuck-") ? 12 : CHROME_LIMIT)
if fault == "stuck-written" { watchdog.at(.write); watchdog.writing(0); watchdog.writing(1); stick() }
if fault == "stuck-report" { watchdog.at(.report); print("{\"exit\":0}"); fflush(stdout); stick() }
if fault == "gone" {
    // It dies after the last check, so its children can't be listed any more.
    let stop = a.launch()
    kill(NSRunningApplication.runningApplications(withBundleIdentifier: chromeID)[0].processIdentifier, SIGKILL)
    sleep(1)
    print("gone", stop == nil, a.quit().map { "\($0)" })
    exit(0)
}
if fault == "stuck-kept" {
    // The try is over and a person has the window. The watchdog's 12 s pass meanwhile.
    let stop = a.launch()
    watchdog.rest()
    print("kept", stop == nil); fflush(stdout)
    chromeKeep(a.kept())
    print("over", a.info["quitBy"] ?? "-", a.info["left"] ?? "-", FileManager.default.fileExists(atPath: profile))
    exit(0)
}
let r = chromeTry(o, a)
func show(_ key: String) -> Any { a.info[key] ?? "-" }
print(fault, "stage", r.stage, "failure", r.failure ?? "-", "end", r.end?.rawValue ?? "-", "bound", r.bound, "quit", r.quit,
      "others", show("others"), "opener", a.state["opener"]!, "by", show("quitBy"), "family", show("family"), "listeners", show("listeners"),
      "left", (a.info["left"] as? [String])?.joined(separator: ", ") ?? "-", "waited", (a.info["childrenMs"] as? Int).map { $0 / 1000 } ?? "-",
      "trust", (a.info["trust"] as? [String])?.joined(separator: ", ") ?? "-")
SWIFT
} > "$dir/c/main.swift"
swiftc -swift-version 5 -suppress-warnings -o "$dir/c/run" "$dir/c/main.swift"
offline "$dir/c/run"
# What the helper really runs: the name of the call and its two answers.
grep -q "ObjC.bindFunction('AXIsProcessTrusted', \['bool', \[\]\]); \$.exit(\$.AXIsProcessTrusted() ? 10 : 11)" "$src" || { echo 'FAIL trust question'; exit 1; }
bad=0; mine="^$app/Contents/MacOS/Standin"
say() { echo "FAIL $1"; bad=1; }
# expect NAME PATTERN [FILE...]: the files exist only for this run.
expect() {
    name=$1 want=$2; shift 2
    rm -rf "$dir/profile-1"; rm -f "$dir/handed" "$dir/asked" "$dir/signalled" "$dir/pid" "$dir/child"; mkdir -m 700 "$dir/profile-1"
    for f in "$@"; do touch "$dir/$f"; done
    out=$("$dir/c/run" "$name" "$dir/profile-1" ${word:+"$word"} 2>&1) || true
    for f in "$@"; do rm -f "$dir/$f"; done
    echo "$out"
    printf '%s' "$out" | grep -q -- "$want" || say "$name"
}
count() { pgrep -f "$mine" | wc -l | tr -d ' '; }
none() { [ "$(count)" = 0 ] || say "left running after $1"; }
unrun() { [ ! -e "$dir/handed" ] || say "$1: Chrome ran before the refusal"; }
# Only processes our stand-in wrote down.
end_child() { kill "$(cat "$dir/child")" || say "$1: no child to leave behind"; }
# One that stays must not reach the next case: it names the same profile folder and would count there too.
end_handler() {
    kill -KILL "$(cat "$dir/handler-pid")" || say "$1: no handler left behind"
    i=0; while kill -0 "$(cat "$dir/handler-pid")" 2>/dev/null && [ $i -lt 50 ]; do sleep 0.1; i=$((i + 1)); done
    [ $i -lt 50 ] || say "$1: handler still there"
    rm -f "$dir/handler-pid"
}
clean='bound true quit true'
expect real "stage page failure noWindow end - $clean others 0 opener opened by browserClose family 2 listeners 0 left - waited 0 trust exit 10, exit 11\$"
none real
[ "$(cat "$dir/handed")" = '[0, 1, 2, 3, 4] itself default / HOME,LOGNAME,PATH,SHELL,TMPDIR,USER' ] || say "handed: $(cat "$dir/handed")"
printf 'Browser.getVersion - false false\nTarget.createTarget http://127.0.0.1:8123/deskhand/%s true true\nBrowser.close - false false' \
    aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa | cmp -s - "$dir/asked" || say "asked: $(cat "$dir/asked")"
expect refused "failure noWindow end - $clean .*opener refused by browserClose" refuse
expect unanswered "failure noWindow end - $clean .*opener greeted by browserClose" mute
expect badDisk 'stage launch failure chromeSignature end - bound false quit true'; unrun badDisk
expect wrongCode 'stage launch failure - end identity bound false quit true'; unrun wrongCode; none wrongCode
# macOS must say yes to a plain start and no to one with the setting. The report keeps both answers as they came.
while read -r says end answers; do
    echo "$says" > "$dir/who-says"
    expect "trust-$says" "stage launch failure - end $end bound false quit true .* trust $answers\$" < /dev/null; unrun "trust $says"
done <<'X'
yes trustShared exit 10, exit 10
no trustUnclear exit 11, exit 11
swapped trustUnclear exit 11, exit 10
odd trustUnclear exit 10, exit 1
dies trustUnclear signal 9, signal 9
hangs trustUnclear timeout, timeout
stuck trustUnclear notContinued, notContinued
lost trustUnclear lost, lost
X
chmod -x "$dir/who"; expect trust-none 'end trustUnclear bound false quit true .* trust notStarted, notStarted$'; unrun 'trust none'
chmod +x "$dir/who"
rm "$dir/who-says"
[ -z "$(pgrep -f "^$dir/who")" ] || say 'trust question left running'
# A killed child that doesn't end: the try still ends, names it, never starts Chrome and never says all is gone.
end_spared() {   # NAME PROGRAM COUNT, after its expect
    [ "$(wc -l < "$dir/spared" | tr -d ' ')" = "$3" ] || say "$1: not $3 spared"
    for pid in $(cat "$dir/spared" 2>/dev/null); do
        printf '%s' "$out" | grep -q "$2 pid $pid started 1[0-9]*" || say "$1: $pid not named"
        kill -KILL "$pid" || say "$1: $pid had ended"
        i=0; while kill -0 "$pid" 2>/dev/null && [ $i -lt 50 ]; do sleep 0.1; i=$((i + 1)); done
        [ $i -lt 50 ] || say "$1: $pid still there"
    done
    rm -f "$dir/spared"
}
expect spare-control 'stage launch failure - end childrenLeft bound false quit false .* trust -$'; unrun spare-control; end_spared spare-control true 1
echo hangs > "$dir/who-says"
expect spare-trust 'stage launch failure - end trustUnclear bound false quit false .* trust timeout, timeout$'; unrun spare-trust; end_spared spare-trust who 2
rm "$dir/who-says"
expect spare-chrome 'stage launch failure - end identity bound false quit false .* trust exit 10, exit 11$'; unrun spare-chrome; end_spared spare-chrome Standin 1
none spare-chrome
# One that takes 2 s to end is waited for and spoils nothing.
expect late-control "stage page failure noWindow end - $clean .*left - "; none late-control
# Another copy already running stays untouched, and one that ends just after ours is noticed.
open -n -g -a "$app"; sleep 1; first=$(pgrep -f "$mine")
expect second "failure noWindow end - $clean others 1 .*family 2 "
[ "$(pgrep -f "$mine")" = "$first" ] || say 'touched the other copy'
echo "$first" > "$dir/takes"; expect takes "end othersChanged $clean others 1"; rm "$dir/takes"
none takes
# Listening, in our Chrome or in its detached crash handler.
expect listens "end listener $clean .*family 2 listeners 1" listen
expect handler "failure noWindow end - $clean .*family 3 listeners 0" handler
expect handlerListens "end listener $clean .*family 3 listeners 1" handler handlerListens
# One that goes a while after Chrome, as its updater does, isn't left behind; one that stays is named.
expect handlerSlow "failure noWindow end - $clean .*family 3 listeners 0 left - waited [6-9] " handler handlerSlow
none handlerSlow
expect handlerStays 'end childrenLeft bound true quit false .*family 3 .*left crash_handler pid [0-9]* started 1[0-9]* waited 2[0-2] ' handler handlerStays; end_handler handlerStays
expect lateHandler 'end childrenLeft bound true quit false .*family 2 .*left crash_handler pid [0-9]* started 1[0-9]* ' lateHandler handlerStays; end_handler lateHandler
expect orphan 'end childrenLeft bound true quit false .*by browserClose .*left sleep pid [0-9]* started 1[0-9]* ' orphan; end_child orphan
expect lateChild 'end childrenLeft bound true quit false .*family 2 .*left sleep pid [0-9]* started 1[0-9]* ' lateChild; end_child lateChild
# Browser.close, then the pipe, then one signal.
expect deaf 'end quitForced bound true quit false .*by pipeClosed' deaf; [ ! -e "$dir/signalled" ] || say 'signalled too early'
expect signal 'end quitForced bound true quit false .*by signal' deaf staysOpen; none signal
expect stubborn 'end notQuit bound true quit false .*by -' deaf staysOpen stubborn
[ "$(pgrep -f "$mine")" = "$(cat "$dir/pid")" ] || say 'killed a Chrome that ignored us'
kill -KILL "$(cat "$dir/pid")"; end_child stubborn
expect early 'stage launch failure - end exitedEarly bound .* quit false' early
expect crash 'stage page failure - end exitedEarly bound true quit false' crash; end_child crash
expect gone 'gone true .*exitedEarly'; end_child gone
# The helper is killed while Chrome runs: the pipe closes and Chrome ends by itself, without a signal.
orphaned() {
    rm -rf "$dir/profile-1"; rm -f "$dir/asked" "$dir/signalled" "$dir/pid" "$dir/child"; mkdir -m 700 "$dir/profile-1"
    "$dir/c/run" killed "$dir/profile-1" > /dev/null 2>&1 & helper=$!
    i=0; until grep -q createTarget "$dir/asked" 2>/dev/null || [ $i = 100 ]; do sleep 0.1; i=$((i + 1)); done
    [ $i -lt 100 ] || say "$1: page never asked for"
    kill -KILL $helper || say "$1: the helper had ended before the kill"
    wait $helper 2>/dev/null || true
    i=0; while kill -0 "$(cat "$dir/pid")" 2>/dev/null && [ $i -lt $2 ]; do sleep 0.1; i=$((i + 1)); done
    [ ! -e "$dir/signalled" ] || say "$1: signalled"
}
orphaned killed 50; none killed
# One that ignores the closed pipe is seen to stay, so the check above can fail.
touch "$dir/staysOpen"; orphaned killedStays 20; rm "$dir/staysOpen"
if kill -KILL "$(cat "$dir/pid")"; then end_child killedStays; else say 'killedStays: gone too'; fi
echo "killed checked"
# The main thread is stuck. The watchdog says where, kills a Chrome that never ran and leaves one that has run alone.
# stuck NAME STEP FIELDS [FILE...]: FIELDS as u and ?, in the plan's order
stuck() {
    name=$1 step=$2 states=$3; shift 3; since=$(date +%s)
    expect "$name" "\"stage\":\"$step\"" "$@"
    took=$(( $(date +%s) - since )); [ $took -ge 11 ] && [ $took -le 20 ] || say "$name: ended after $took s"
    /usr/bin/python3 -I -c 'import json, sys
row = json.loads(sys.argv[1].strip().splitlines()[-1])
assert (row["site"], row["fields"][0]["label"]) == (("httpbin", "Customer name") if sys.argv[3] else ("ours", "Name")), row
assert [f["state"] for f in row["fields"]] == [{"u": "untouched", "?": "uncertain"}[c] for c in sys.argv[2]], row
assert (row["end"], row["exit"], row["quit"], row["done"], row["mode"]) == ("stuck", 6, False, False, "probe"), row' "$out" "$states" "${word:-}" || say "$name: report"
}
stuck stuck-before signature uuuuu; unrun stuck-before; none stuck-before
stuck stuck-suspended identity uuuuu; unrun stuck-suspended
i=0; while [ "$(count)" != 0 ] && [ $i -lt 20 ]; do sleep 0.1; i=$((i + 1)); done; none stuck-suspended
# These have run. The closed pipe ends one; one that ignores the pipe is still there, so nobody killed it.
ends() { i=0; while kill -0 "$(cat "$dir/pid")" 2>/dev/null && [ $i -lt 50 ]; do sleep 0.1; i=$((i + 1)); done; none "$1"; [ ! -e "$dir/signalled" ] || say "$1: signalled"; }
stays() {
    sleep 2; [ ! -e "$dir/signalled" ] || say "$1: signalled"
    if kill -KILL "$(cat "$dir/pid")"; then end_child "$1"; else say "$1: a Chrome that had run is gone"; fi
}
stuck stuck-running look uuuuu; ends stuck-running
touch "$dir/staysOpen"
stuck stuck-stays look uuuuu; stays stuck-stays
stuck stuck-resume resume uuuuu; stays stuck-resume
rm "$dir/staysOpen"
stuck stuck-written write '??uuu'; unrun stuck-written
word=httpbin; stuck stuck-written write '??uuu'; unrun stuck-written; word=
# A full report that is out already stands: the watchdog adds nothing to it.
expect stuck-report '^{"exit":0}$'; [ "$out" = '{"exit":0}' ] || say 'stuck-report: something was added'
# Started before the parent check, and between the longest normal run and the worker's own limit.
grep -A 3 '^case "--chrome-try":' "$src" | grep -n . | grep -q '^3:    watchdog.start(' || say 'watchdog not started first'
limit=$(sed -n 's/^let CHROME_LIMIT = \([0-9]*\)\.0$/\1/p' "$src") worker=$(sed -n 's/^TIMEOUT = \([0-9]*\)$/\1/p' synthetics/deskhand_chrome.py)
[ "$limit" -ge 150 ] && [ "$limit" -le $((worker - 10)) ] || say "watchdog limit $limit, worker $worker"
echo "stuck checked"
# Each start stays well under 90 s, where the driver and the stand-in end by themselves.
# A person has the window: nothing ends Chrome while there is one, or while that can't be told, however long it takes.
keeps() {   # starts one; SEEN PAGES are what Accessibility and Chrome itself say, SEEN - for no answer
    rm -rf "$dir/profile-1"; rm -f "$dir/asked" "$dir/counted" "$dir/signalled" "$dir/pid" "$dir/child" "$dir/profile-1-closed.json"; mkdir -m 700 "$dir/profile-1"
    now "$1" "$2"
    "$dir/c/run" stuck-kept "$dir/profile-1" > "$dir/kept" 2>&1 & helper=$!
    i=0; until grep -q '^kept true' "$dir/kept" || [ $i = 100 ]; do sleep 0.1; i=$((i + 1)); done
    [ $i -lt 100 ] || say "kept: not started: $(cat "$dir/kept")"
}
now() { for x in "seen $1" "pages $2"; do set -- $x; if [ "$2" = - ]; then rm -f "$dir/$1"; else echo "$2" > "$dir/$1.new"; mv "$dir/$1.new" "$dir/$1"; fi; done; }
stays_kept() { sleep "$2"; kill -0 $helper 2>/dev/null && kill -0 "$(cat "$dir/pid")" 2>/dev/null && [ ! -e "$dir/asked" ] && [ -d "$dir/profile-1" ] || say "kept: ended although $1"; }
over() {    # WHAT LINE RECORD: what the helper wrote down when it closed Chrome
    i=0; while kill -0 $helper 2>/dev/null && [ $i -lt 400 ]; do sleep 0.1; i=$((i + 1)); done
    if kill -0 $helper 2>/dev/null; then say "kept, $1: still waiting"; kill $helper; fi
    wait $helper || say "kept, $1: helper failed"
    [ "$(tail -1 "$dir/kept")" = "$2" ] || say "kept, $1: $(cat "$dir/kept")"
    none "kept, $1"; [ ! -e "$dir/signalled" ] || say "kept, $1: signalled"
    sed 's/"at":1[0-9]*,//' "$dir/profile-1-closed.json" 2>/dev/null | grep -qxF "$3" && [ "$(stat -f %Lp "$dir/profile-1-closed.json")" = 600 ] || say "kept, $1: wrote down $(cat "$dir/profile-1-closed.json" 2>&1)"
}
closed='over browserClose - false'
none3='{"looks":[[0,0],[0,0],[0,0]],"running":true,"schema":"closed1"}'
# macOS goes on listing the window of a closed page, off the screen, as it does for a minimized one (seen on Dec 29, 2026).
# The stand-in's list does the same, so a helper that asks that list waits for ever here.
echo 1 > "$dir/drawn"
keeps 1 1; stays_kept 'there is a window' 16; [ ! -e "$dir/profile-1-closed.json" ] || say 'kept: a close was written down too early'   # past the watchdog's limit
echo 1 > "$dir/away"; now 0 1; stays_kept 'its window is minimized or on another desktop' 9
now 0 2; sleep 5; now 0 1; stays_kept 'a second page is left' 9
now 0 0; over 'last page closed' "$closed" "$none3"
# Never on the screen when the person got it: no difference.
keeps 0 1; stays_kept 'ours was on another desktop from the start' 9
now 1 0; stays_kept 'Accessibility still sees a window' 9
now - 0; stays_kept "Accessibility doesn't answer" 9
now 0 error; stays_kept 'Chrome refuses the question' 9
now 0 0; over 'closed on another desktop' "$closed" "$none3"; rm "$dir/away"
# An answer that comes late doesn't count. Without any it asks only once: questions that pile up would fill the pipe and block the helper.
keeps 0 late; stays_kept "Chrome's answers come too late" 18; [ "$(cat "$dir/counted" 2>/dev/null || echo 0)" -ge 3 ] || say 'kept: a late answer ended the asking'; rm -f "$dir/counted"
now 0 0; over 'answers in time again' "$closed" "$none3"
keeps 0 mute; stays_kept "Chrome doesn't answer" 16; [ "$(cat "$dir/counted" 2>/dev/null || echo 0)" = 1 ] || say "kept: asked $(cat "$dir/counted" 2>/dev/null || echo 0) times without an answer"
kill -KILL "$(cat "$dir/child")"; kill -KILL "$(cat "$dir/pid")"; over 'Chrome quit by the person' 'over - - false' '{"looks":[[0,null],[0,null],[0,null]],"running":false,"schema":"closed1"}'
# A process of ours that stays may still use the profile.
touch "$dir/orphan"; keeps 1 1; now 0 0; i=0; while kill -0 $helper 2>/dev/null && [ $i -lt 500 ]; do sleep 0.1; i=$((i + 1)); done; rm "$dir/orphan"
if kill -0 $helper 2>/dev/null; then kill $helper; fi
grep -q '^over browserClose .*sleep pid [0-9]* started 1[0-9]*.* true$' "$dir/kept" || say "kept, something stays: $(cat "$dir/kept")"; end_child 'kept orphan'
rm -f "$dir/seen" "$dir/drawn" "$dir/pages"
grep -A 3 '    let kept = app.kept()' "$src" | tr -d '\n' | grep -q 'watchdog.rest().*tell(r.done ? .ok : .failed, row).*chromeKeep(kept)' || say 'the watchdog can end a kept window'
echo "kept checked"
expect promptFirst 'stage launch failure promptOpen end - bound false quit true'; unrun promptFirst
expect nolistFirst 'stage launch failure promptUnreadable end - bound false quit true'
expect promptLater "end prompt .*quit true"
expect nolistLater "end promptUnreadable .*quit true"
none question
mv "$app" "$dir/Away.app"; expect missing 'stage launch failure - end launchRefused bound false quit true'; mv "$dir/Away.app" "$app"
mkdir -m 700 "$dir/profile-2"; touch "$dir/profile-2/x"
[ "$("$dir/c/run" used "$dir/profile-2")" = options ] || say 'used profile accepted'
mkdir -m 755 "$dir/profile-3"; [ "$("$dir/c/run" open "$dir/profile-3")" = options ] || say 'shared profile accepted'
mkdir -m 700 "$dir/other"; [ "$("$dir/c/run" name "$dir/other")" = options ] || say 'profile name'
[ $bad = 0 ] && echo PASS
exit $bad
