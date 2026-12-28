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
# Values are set, nothing is ever pressed: no drop-down, no checkbox, no send button.
if sed -n '/^\/\/ BEGIN chrome policy/,/^\/\/ MARK: main/p' "$src" | grep -n 'PerformAction\|CGEvent'; then echo 'FAIL the Chrome part presses something'; exit 1; fi
policy() {
    sed -n '/^func normalizeReadBack(/,/^}/p' "$src"
    sed -n '/^func fixtureURL(/,/^}/p' "$src"
    sed -n '/^\/\/ BEGIN chrome policy/,/^\/\/ END chrome policy/p' "$src"
}

mkdir "$dir/a" "$dir/b" "$dir/c"
{ echo 'import Foundation'; policy; cat <<'SWIFT'
let url = "http://127.0.0.1:8123/deskhand/" + String(repeating: "a", count: 32)
func options(_ mode: String = "fill", _ page: String = "5", _ settle: String = "1", _ launch: String = "5",
             _ ax: String = "attribute", at: String = url) -> ChromeOptions? {
    ChromeOptions([mode, at, "/p", page, settle, launch, ax], profileOK: { $0 == "/p" })
}
final class World: ChromeWorld {
    let fault: String
    var now = 0.0, bound = false, trace = "", checks = 0, views = 0, writes = [Int]()
    var wrote: Bool { !writes.isEmpty }
    init(_ fault: String) { self.fault = fault }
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
        var v = ChromeView()
        if fault == "noWindow" { return v }
        v.windows = 1
        if fault == "slow" && now < 2 { return v }
        if fault == "noPage" { return v }
        v.ours = fault == "manyPages" ? 2 : fault == "pageGone" && wrote ? 0 : 1
        if fault == "manyMatches" { (v.why, v.at) = ("manyMatches", 2); return v }
        v.found = chromePlan.map { ChromeControl(role: $0.role, labels: [$0.label], value: "", usable: true) }
        v.texts = [chromeRest] + chromePlan.map { $0.line + "empty" }
        for i in writes { v.found[i].value = chromePlan[i].text; v.texts[i + 1] = chromePlan[i].heard; v.found[i].usable = false }
        switch fault {
        case "notEligible": v.found[3].usable = false
        case "notEmpty": v.found[3].value = "x"
        case "unreadable": v.found[3].value = nil
        case "noMirror": v.texts.removeLast()
        case "twoMirrors": v.texts.append("Name heard: empty")
        case "otherPage": v.stop = .end(.otherPage)
        case "password": v.stop = .fail("passwordField")
        // Between the look that found all well and the next write: views 1 and 3 pass, 2 and 4 come right before a write.
        case "changedBefore1" where views >= 2: v.found[3].value = "x"
        case "changedBefore2" where views >= 4: v.found[0].value = "x"
        case "swappedBefore2" where views >= 4: v.same = false
        // After the third write, with two fields done: both are gone, or the first lost its value and the second its line.
        case "cleared" where writes.count == 3:
            for i in writes { v.found[i].value = ""; v.texts[i + 1] = chromePlan[i].line + "empty" }
        case "twoChanged" where writes.count == 3: v.found[0].value = "Cedar"; v.texts.remove(at: 2)
        case "passwordBefore2" where views >= 4: v.stop = .fail("passwordField")
        case "otherAtEnd" where record: v.stop = .end(.otherProcess)
        default: break
        }
        // From here on faults show after the second write, so one field is done and two never start.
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
        default: break
        }
        return v
    }
    func write(_ i: Int) -> Bool { trace += "\(i)"; writes.append(i); return !(fault == "writeRefused" && i == 1) }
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
    ("ok", "probe", "complete", "uuuu", nil, nil, nil, "LRIQUS"),
    ("ok", "fill", "complete", "vvvv", nil, nil, nil, "L0123RIQUS"),
    ("slow", "fill", "complete", "vvvv", nil, nil, nil, "LA0123RIQUS"),
    ("idleFirst", "fill", "launch", "uuuu", "notIdle", nil, nil, "QUS"),
    ("idleLater", "fill", "page", "uuuu", "notIdle", nil, nil, "LRIQUS"),
    ("front", "fill", "page", "uuuu", nil, nil, .foreground, "LIQUS"),
    ("unsigned", "fill", "launch", "uuuu", "chromeSignature", nil, nil, "LQUS"),
    ("refused", "fill", "launch", "uuuu", nil, nil, .launchRefused, "LQUS"),
    ("unknown", "fill", "launch", "uuuu", nil, nil, .launchUnknown, "LQUS"),
    ("control", "fill", "launch", "uuuu", nil, nil, .controlInvalid, "LQUS"),
    ("identity", "fill", "launch", "uuuu", nil, nil, .identity, "LIQUS"),
    ("noWindow", "probe", "page", "uuuu", "noWindow", nil, nil, "LARIQUS"),
    ("noPage", "probe", "page", "uuuu", "noPage", nil, nil, "LARIQUS"),
    ("manyPages", "probe", "page", "uuuu", "manyPages", nil, nil, "LARIQUS"),
    ("manyMatches", "fill", "page", "uuuu", "manyMatches", 2, nil, "LARIQUS"),
    ("noMirror", "fill", "page", "uuuu", "mirrorMismatch", 3, nil, "LARIQUS"),
    ("twoMirrors", "fill", "page", "uuuu", "mirrorMismatch", 0, nil, "LARIQUS"),
    ("otherPage", "fill", "page", "uuuu", nil, nil, .otherPage, "LIQUS"),
    ("password", "fill", "page", "uuuu", "passwordField", nil, nil, "LRIQUS"),
    // The last field can't be filled, so the first isn't either.
    ("notEligible", "fill", "page", "uuuu", "notEligible", 3, nil, "LARIQUS"),
    ("notEligible", "probe", "page", "uuuu", "notEligible", 3, nil, "LARIQUS"),
    ("notEmpty", "fill", "page", "uuuu", "notEmpty", 3, nil, "LARIQUS"),
    ("unreadable", "fill", "page", "uuuu", "notEmpty", 3, nil, "LARIQUS"),
    ("changedBefore1", "fill", "field", "uuuu", "notEmpty", 3, nil, "LRIQUS"),
    ("changedBefore2", "fill", "field", "?uuu", "valueMismatch", 0, nil, "L0RIQUS"),
    ("passwordBefore2", "fill", "field", "vuuu", "passwordField", nil, nil, "L0RIQUS"),
    ("writeRefused", "fill", "write", "v?uu", "writeRefused", 1, nil, "L01RIQUS"),
    ("idleAfterWrite", "fill", "readback", "?uuu", "notIdle", nil, nil, "L0RIQUS"),
    ("ignored", "fill", "readback", "v?uu", "valueMismatch", 1, nil, "L01ARIQUS"),
    ("near", "fill", "readback", "v?uu", "valueMismatch", 1, nil, "L01ARIQUS"),
    ("mirrorStays", "fill", "readback", "v?uu", "mirrorMismatch", 1, nil, "L01ARIQUS"),
    ("mirrorGone", "fill", "readback", "v?uu", "mirrorMismatch", 1, nil, "L01ARIQUS"),
    ("firstChanged", "fill", "readback", "??uu", "valueMismatch", 0, nil, "L01ARIQUS"),
    ("nextFilled", "fill", "readback", "v?uu", "notEmpty", 2, nil, "L01ARIQUS"),
    ("nextLocked", "fill", "readback", "v?uu", "notEligible", 2, nil, "L01ARIQUS"),
    ("sent", "fill", "readback", "v?uu", "restChanged", nil, nil, "L01ARIQUS"),
    ("swapped", "fill", "readback", "??uu", "fieldChanged", nil, nil, "L01ARIQUS"),
    ("vanished", "fill", "readback", "??uu", "noMatch", 1, nil, "L01ARIQUS"),
    // Verified means the last look still shows it, whichever field the failure is about and also when it names none.
    ("swappedBefore2", "fill", "field", "?uuu", "fieldChanged", nil, nil, "L0RIQUS"),
    ("cleared", "fill", "readback", "???u", "valueMismatch", 0, nil, "L012ARIQUS"),
    ("twoChanged", "fill", "readback", "???u", "valueMismatch", 0, nil, "L012ARIQUS"),
    ("secondPage", "fill", "readback", "??uu", "manyPages", nil, nil, "L01ARIQUS"),
    ("unreadLater", "fill", "readback", "??uu", nil, nil, .otherProcess, "L01IQUS"),
    // No look after the write: the one just before it counts.
    ("idleAfterWrite2", "fill", "readback", "v?uu", "notIdle", nil, nil, "L01RIQUS"),
    ("passwordLater", "fill", "readback", "v?uu", "passwordField", nil, nil, "L01RIQUS"),
    ("pageGone", "fill", "readback", "?uuu", "noPage", nil, nil, "L0ARIQUS"),
    ("stays", "fill", "complete", "vvvv", nil, nil, .notQuit, "L0123RIQUS"),
    ("both ends", "probe", "complete", "uuuu", nil, nil, .childrenLeft, "LRIQUS"),
    ("lateFront", "fill", "complete", "vvvv", nil, nil, .foreground, "L0123RIQUS"),
    ("latePrompt", "probe", "complete", "uuuu", nil, nil, .prompt, "LRIQUS"),
    ("otherAtEnd", "probe", "complete", "uuuu", nil, nil, .otherProcess, "LRIQUS"),
    ("listens", "probe", "complete", "uuuu", nil, nil, .listener, "LRIQUS"),
    ("othersLater", "probe", "complete", "uuuu", nil, nil, .othersChanged, "LRIQUS"),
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
for (states, word) in [("uuuu", "untouched"), ("vvvv", "verified"), ("vvuu", "partial"), ("v?uu", "uncertain"), ("???v", "uncertain")] {
    var r = ChromeReceipt()
    r.fields = states.map { $0 == "u" ? "untouched" : $0 == "v" ? "verified" : "uncertain" }
    expect(r.setter == word, "\(states) \(r.setter)")
}
expect(Set(chromePlan.map { $0.label }).count == chromePlan.count && chromePlan.allSatisfy { !$0.text.isEmpty && ($0.role == "AXTextArea" || !$0.text.contains("\n")) }, "plan")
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
expect(list.allSatisfy { $0.hasPrefix("--") && !$0.contains("remote-debugging-port") && !$0.contains(url) }, "a port, or a page Chrome opens itself")
expect(list.suffix(2) == ["--no-startup-window", "--remote-debugging-pipe"], "pipe")
expect(!list.contains("--force-renderer-accessibility") &&
       options("fill", "5", "1", "5", "switch")!.arguments.contains("--force-renderer-accessibility"), "ax switch")
print("policy", rows.count, "bad", bad)
exit(bad == 0 ? 0 : 1)
SWIFT
} > "$dir/a/main.swift"
swiftc -swift-version 5 -o "$dir/a/run" "$dir/a/main.swift"; offline "$dir/a/run"; "$dir/a/run"

{ cat <<'SWIFT'
import Foundation
enum AXError: Int { case success, attributeUnsupported, noValue, failure = -25200, handedOn = -25208 }
final class AXUIElement: NSObject {
    var a: [String: Any], kids: [AXUIElement], pid: Int32 = 7
    init(_ role: String, _ a: [String: Any] = [:], _ kids: [AXUIElement] = []) {
        self.a = a; self.a["AXRole"] = role; self.kids = kids
    }
}
let kAXWindowsAttribute = "AXWindows", kAXChildrenAttribute = "AXChildren", kAXRoleAttribute = "AXRole",
    kAXValueAttribute = "AXValue", kAXEnabledAttribute = "AXEnabled"
let WEB_DEPTH = 40, nativeStart: UInt64 = 0
var readsInsideOther = 0
func fixtureRead(_ el: AXUIElement, _ key: String) -> (AXError, Any?) {
    if el.a["trap"] != nil { readsInsideOther += 1 }
    if key == kAXWindowsAttribute { return (.success, el.kids) }
    if key == enhanced, el.a["enable"] as? String == "unreadable" { return (.failure, nil) }
    return el.a[key].map { (.success, $0) } ?? (.attributeUnsupported, nil)
}
func attr(_ el: AXUIElement, _ key: String) -> AnyObject? { fixtureRead(el, key).1 as AnyObject? }
func str(_ el: AXUIElement, _ key: String) -> String? { attr(el, key) as? String }
func children(_ el: AXUIElement) -> [AXUIElement] { el.kids }
func AXUIElementGetPid(_ el: AXUIElement, _ pid: inout Int32) -> AXError { pid = el.pid; return .success }
func AXUIElementCopyActionNames(_ el: AXUIElement, _ names: inout CFArray?) -> AXError {
    guard let list = el.a["actions"] as? [String] else { return .failure }
    names = list as CFArray; return .success
}
func layer0Windows(pid: Int32) -> [Int] { [1] }
func fieldValue(_ el: AXUIElement) -> String? { str(el, "AXValue") }
func labelSources(_ el: AXUIElement) -> [String: String] {
    ["title": "AXTitle", "placeholder": "AXPlaceholderValue"].compactMapValues { str(el, $0) }
}
func valueSettable(_ el: AXUIElement) -> Bool { el.a["fixed"] == nil }
func isSecure(_ el: AXUIElement) -> Bool { str(el, "AXSubrole") == "AXSecureTextField" }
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
SWIFT
policy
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
    "secureHidden": .fail("passwordField"), "secureInstead": .fail("passwordField"), "frame": .fail("unreadFrame")]
for fault in Array(form.keys) + Array(stops.keys) {
    readsInsideOther = 0; setValues = 0
    let inputs = chromePlan.map { AXUIElement($0.role, ["AXTitle": $0.label, "AXValue": "", "AXEnabled": true, "actions": ["AXConfirm"]]) }
    let email = inputs[1]
    if fault == "secureInstead" { email.a["AXSubrole"] = "AXSecureTextField" }
    if ["fixed", "hidden"].contains(fault) { email.a[fault] = true }
    if fault == "disabled" { email.a["AXEnabled"] = false }
    if fault == "label" { email.a["AXTitle"] = "email" }
    if fault == "popup" { email.a["AXRole"] = "AXPopUpButton" }
    if fault == "area" { email.a["AXRole"] = "AXTextArea" }
    if fault == "one" { inputs[0].a["AXPlaceholderValue"] = "Email"; email.a["AXTitle"] = "Other" }
    if fault == "twoSources" { inputs[2].a["AXPlaceholderValue"] = "Email" }
    let topic = AXUIElement("AXPopUpButton", ["AXTitle": "Topic", "AXValue": "Choose one", "fixed": true, "actions": ["AXPress", "AXShowMenu"]])
    let copy = AXUIElement("AXCheckBox", ["AXTitle": "Send me a copy", "AXValue": 0, "fixed": true])
    var body = inputs.enumerated().filter { fault != "none" || $0.offset != 1 }.map { row($0.element) }
    body += [row(topic), row(copy), row(AXUIElement("AXButton", ["AXTitle": fault == "button" ? "Email" : "Send", "actions": ["AXPress"]]))]
    let extra = AXUIElement(fault == "twoBox" ? "AXCheckBox" : "AXTextField", ["AXTitle": "Email", "AXValue": "", "AXEnabled": fault != "twoDisabled"])
    if fault == "twoHidden" { extra.a["hidden"] = true }
    if ["two", "twoHidden", "twoDisabled", "twoBox"].contains(fault) { body.append(extra) }
    if fault.hasPrefix("secure") && fault != "secureInstead" {
        body.append(AXUIElement("AXTextField", ["AXTitle": "Password", "AXSubrole": "AXSecureTextField"]))
        if fault == "secureHidden" { body.last!.a["hidden"] = true }
    }
    let lines = chromePlan.map { text($0.line + "empty") }
    body += [row(text(chromeRest))] + lines.map { row($0) }
    let trap = AXUIElement("AXTextField", ["trap": true, "AXValue": "private"])
    // A frame inside our page that we don't read could hold a password field.
    if fault == "frame" { body.append(AXUIElement("AXWebArea", ["AXURL": "about:srcdoc"], [trap])) }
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
    expect(readsInsideOther == 0, "\(fault) read inside something else")
    guard v.stop == nil, let want = form[fault] else { continue }
    let wrong = v.wrong(0)
    expect(wrong?.why == want?.0 && wrong?.at == want?.1, "\(fault) wrong \(String(describing: wrong))")
    expect(r.nodes.count > 4 && JSONSerialization.isValidJSONObject(["n": r.nodes, "i": r.info]), "\(fault) record")
    if !["ok", "crlf"].contains(fault) { continue }
    let kinds = r.info["controls"] as! [[String: Any]]
    expect(kinds.map { $0["role"] as! String } == ["AXTextField", "AXTextField", "AXTextField", "AXTextArea", "AXPopUpButton", "AXCheckBox"], "kinds")
    guard kinds.count == 6 else { continue }
    expect(kinds[4]["actions"] as? [String] == ["AXPress", "AXShowMenu"] && kinds[4]["settable"] as? Bool == false
           && kinds[5]["actions"] as? [String] == ["(error -25200)"], "what the others allow")
    for i in chromePlan.indices {
        expect(r.write(i) && setValues == i + 1 && inputs[i].a["AXValue"] as? String == chromePlan[i].text, "write \(i)")
        expect(!r.write(i) && setValues == i + 1, "second write \(i)")
        // Chrome may give a text area's line ends back as CR LF.
        if fault == "crlf" && i == 3 { inputs[i].a["AXValue"] = "First line\r\nSecond line" }
        expect(r.view(record: false).wrong(i + 1)?.why == "mirrorMismatch", "page didn't notice \(i)")
        lines[i].a["AXValue"] = chromePlan[i].heard
        expect(r.view(record: false).wrong(i + 1) == nil, "filled \(i)")
    }
    expect(!r.write(4), "no such field")
    expect([topic, copy].allSatisfy { ($0.a["AXValue"] as? String ?? "0") != "" } && topic.a["AXValue"] as? String == "Choose one", "others untouched")
    // Another element with the same label and value is not the field we chose.
    body[0].kids = [AXUIElement("AXTextField", ["AXTitle": "Name", "AXValue": chromePlan[0].text, "AXEnabled": true])]
    expect(r.view(record: false).wrong(4)?.why == "fieldChanged", "replaced field")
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
    let child = start("/bin/sleep", ["47"])
    put("child", "\(child.processIdentifier)")
    func handler() {
        let profile = CommandLine.arguments.first { $0.hasPrefix("--user-data-dir=") }!.dropFirst(16)
        start(Bundle.main.bundlePath + "/Contents/Helpers/crash_handler", ["--database=\(profile)/Crashpad", "\(getpid())", side]).waitUntilExit()
    }
    if has("handler") { handler() }
    func leave() -> Never {
        if has("lateHandler") { handler() }   // after the helper made its list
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
    var asked = [String]()
    func say(_ row: [String: Any]) {
        let data = try! JSONSerialization.data(withJSONObject: row) + [0], half = data.count / 2
        // In two parts: a message may arrive split.
        for part in [data[..<half], data[half...]] { Data(part).withUnsafeBytes { _ = write(4, $0.baseAddress!, $0.count) }; usleep(2000) }
    }
    func answer(_ m: [String: Any]) {
        let id = m["id"] as! Int, name = m["method"] as! String, p = m["params"] as! [String: Any]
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
    int stays = has(a[3], "handlerStays");
    for (int i = 0; i < 900 && kill(atoi(a[2]), 0) == 0; i++) usleep(100000);
    usleep(stays ? 15000000 : 500000);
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
func verifiedHash(_ path: String, _ id: String, _ pid: pid_t, team: String) -> Data? {
    if CommandLine.arguments[1] == "wrongCode" && pid != 0 { return Data([2]) }
    return CommandLine.arguments[1] == "badDisk" ? nil : Data([1])
}
let WEB_DEPTH = 40
// No real accessibility call may be made here: this unsigned binary isn't
// trusted, so macOS would show a permission question. The fake element type
// makes any call that isn't replaced a compile error.
final class AXUIElement {}
// Two failures no stand-in can cause: the question can't be resumed, or can't be waited for.
func kill(_ pid: pid_t, _ sig: Int32) -> Int32 {
    if CommandLine.arguments[1] == "trust-stuck" && sig == SIGCONT { errno = EPERM; return -1 }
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
func fixtureRead(_ el: AXUIElement, _ key: String) -> (AXError, Any?) { (.noValue, nil) }
func attr(_ el: AXUIElement, _ key: String) -> AnyObject? { nil }
func str(_ el: AXUIElement, _ key: String) -> String? { nil }
func children(_ el: AXUIElement) -> [AXUIElement] { [] }
func fieldValue(_ el: AXUIElement) -> String? { nil }
func valueSettable(_ el: AXUIElement) -> Bool { false }
SWIFT
sed -n '/^func layer0Windows(/,/^}/p' "$src"
echo 'func labelSources(_ el: AXUIElement) -> [String: String] { [:] }; func isSecure(_ el: AXUIElement) -> Bool { true }; func isVisible(_ el: AXUIElement) -> Bool { false }'
# A stand-in for the front app: the real one may change while tests run.
echo 'final class ExternalFront { func same() -> Bool? { true } }'
cat <<X
let standID = "$id"
X
cat <<'SWIFT'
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
        -e 's#CGWindowListCopyWindowInfo(\[.optionOnScreenOnly\], kCGNullWindowID)#standWindows()#'
cat <<'SWIFT'
let fault = CommandLine.arguments[1]
let profile = CommandLine.arguments[2]
guard let o = ChromeOptions(["probe", "http://127.0.0.1:8123/deskhand/" + String(repeating: "a", count: 32),
                             profile, "5", "1", "10", "attribute"], profileOK: chromeProfile) else { print("options"); exit(3) }
// Left open on purpose: nothing but 0-4 may reach Chrome.
precondition(fcntl(1, F_DUPFD, 40) >= 40)
signal(SIGPIPE, SIG_IGN)   // and Chrome must not inherit what we ignore
private let a = ChromeApp(o)
if fault == "gone" {
    // It dies after the last check, so its children can't be listed any more.
    let stop = a.launch()
    kill(NSRunningApplication.runningApplications(withBundleIdentifier: chromeID)[0].processIdentifier, SIGKILL)
    sleep(1)
    print("gone", stop == nil, a.quit().map { "\($0)" })
    exit(0)
}
let r = chromeTry(o, a)
func show(_ key: String) -> Any { a.info[key] ?? "-" }
print(fault, "stage", r.stage, "failure", r.failure ?? "-", "end", r.end?.rawValue ?? "-", "bound", r.bound, "quit", r.quit,
      "others", show("others"), "opener", a.state["opener"]!, "by", show("quitBy"), "family", show("family"), "listeners", show("listeners"),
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
    out=$("$dir/c/run" "$name" "$dir/profile-1" 2>&1) || true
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
expect real "stage page failure noWindow end - $clean others 0 opener opened by browserClose family 2 listeners 0 trust exit 10, exit 11\$"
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
expect handlerStays 'end childrenLeft bound true quit false .*family 3' handler handlerStays; end_handler handlerStays
expect lateHandler 'end childrenLeft bound true quit false .*family 2' lateHandler handlerStays; end_handler lateHandler
expect orphan 'end childrenLeft bound true quit false .*by browserClose' orphan; end_child orphan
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
