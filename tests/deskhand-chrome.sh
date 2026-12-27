#!/bin/sh
# The Chrome try, offline. Three parts, none opens Chrome or shows a window:
# policy (scripted world), tree (production reader over synthetic AX nodes) and
# lifecycle (production launch and quit against a windowless stand-in app).
set -eu
src=helpers/deskhand4/Deskhand.swift
echo "$PWD/$src"; shasum -a 256 "$src"
grep -q '^// BEGIN chrome policy' "$src" || { echo 'FAIL no chrome policy'; exit 1; }
dir=$(cd "$(mktemp -d)" && pwd -P)
lsreg=/System/Library/Frameworks/CoreServices.framework/Frameworks/LaunchServices.framework/Support/lsregister
trap '"$lsreg" -u "$dir/Stand.app" >/dev/null 2>&1 || true; rm -rf "$dir"' EXIT
# No program here may link the real accessibility API. Called from an unsigned
# program, it puts a macOS permission question on the owner's screen.
offline() {
    names=$(nm -u "$1") || { echo "FAIL can't inspect $1"; exit 1; }
    if printf '%s\n' "$names" | grep '_AX[A-Z]'; then echo "FAIL $1 would ask for accessibility"; exit 1; fi
}
policy() {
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
    var now = 0.0, bound = false, trace = "", wrote = false, checks = 0, writes = 0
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
        default: return nil
        }
    }
    func launch() -> ChromeStop? {
        trace += "L"
        if fault == "unsigned" { return .fail("chromeSignature") }
        if fault == "refused" { return .end(.launchRefused) }
        if fault == "unknown" { return .end(.launchUnknown) }
        if fault == "notNew" { return .end(.notNew) }
        bound = true
        return fault == "identity" ? .end(.identity) : nil
    }
    func view(record: Bool) -> ChromeView {
        if record { trace += "R" }
        var v = ChromeView()
        if fault == "noWindow" { return v }
        v.windows = 1
        if fault == "slow" && now < 2 { return v }
        if fault == "noPage" { return v }
        v.ours = fault == "manyPages" ? 2 : 1
        v.fields = fault == "noField" ? 0 : fault == "manyFields" ? 2 : 1
        v.eligible = fault != "notEligible"
        v.value = fault == "notEmpty" ? "x" : fault == "unreadable" ? nil : ""
        v.texts = fault == "noMirror" ? [] : [chromeEmpty]
        if fault == "otherPage" { v.stop = .end(.otherPage) }
        if wrote {
            v.value = fault == "ignored" ? "" : fault == "near" ? "Cedar " : "Cedar"
            v.texts = fault == "mirrorStays" || fault == "ignored" ? [chromeEmpty] : fault == "both" ? [chromeEmpty, chromeMirror] : fault == "mirrorGone" ? [] : [chromeMirror]
            v.same = fault != "swapped"
            if fault == "vanished" { v.fields = 0 }
        }
        if fault == "otherAtEnd" && record { v.stop = .end(.otherProcess) }
        return v
    }
    func write() -> Bool { trace += "W"; writes += 1; wrote = true; return fault != "writeRefused" }
    func quit() -> [ChromeStop] {
        trace += "Q"
        return fault == "stays" ? [.end(.notQuit)] : fault == "both ends" ? [.end(.childrenLeft), .end(.othersChanged)] : []
    }
    func settled() -> ChromeStop? { trace += "S"; return fault == "lateFront" ? .end(.foreground) : fault == "latePrompt" ? .end(.prompt) : nil }
}
var bad = 0
func expect(_ ok: Bool, _ what: String) { if !ok { bad += 1; print("FAIL", what) } }
// fault, mode, stage, setter, failure, end, trace
let rows: [(String, String, String, String, String?, ChromeEnd?, String)] = [
    ("ok", "probe", "complete", "untouched", nil, nil, "LRQS"),
    ("ok", "fill", "complete", "verified", nil, nil, "LWRQS"),
    ("slow", "fill", "complete", "verified", nil, nil, "LAWRQS"),
    ("idleFirst", "fill", "launch", "untouched", "notIdle", nil, "QS"),
    ("idleLater", "fill", "page", "untouched", "notIdle", nil, "LRQS"),
    ("front", "fill", "page", "untouched", nil, .foreground, "LQS"),
    ("unsigned", "fill", "launch", "untouched", "chromeSignature", nil, "LQS"),
    ("refused", "fill", "launch", "untouched", nil, .launchRefused, "LQS"),
    ("unknown", "fill", "launch", "untouched", nil, .launchUnknown, "LQS"),
    ("notNew", "fill", "launch", "untouched", nil, .notNew, "LQS"),
    ("identity", "fill", "launch", "untouched", nil, .identity, "LQS"),
    ("noWindow", "probe", "page", "untouched", "noWindow", nil, "LARQS"),
    ("noPage", "probe", "page", "untouched", "noPage", nil, "LARQS"),
    ("manyPages", "probe", "page", "untouched", "manyPages", nil, "LARQS"),
    ("noField", "probe", "page", "untouched", "noField", nil, "LARQS"),
    ("manyFields", "fill", "page", "untouched", "manyFields", nil, "LARQS"),
    ("noMirror", "fill", "page", "untouched", "noMirror", nil, "LARQS"),
    ("otherPage", "fill", "page", "untouched", nil, .otherPage, "LQS"),
    ("notEligible", "fill", "field", "untouched", "notEligible", nil, "LRQS"),
    ("notEligible", "probe", "complete", "untouched", nil, nil, "LRQS"),
    ("notEmpty", "fill", "field", "untouched", "notEmpty", nil, "LRQS"),
    ("unreadable", "fill", "field", "untouched", "notEmpty", nil, "LRQS"),
    ("writeRefused", "fill", "write", "uncertain", "writeRefused", nil, "LWRQS"),
    ("idleAfterWrite", "fill", "readback", "uncertain", "notIdle", nil, "LWRQS"),
    ("ignored", "fill", "readback", "uncertain", "valueMismatch", nil, "LWARQS"),
    ("near", "fill", "readback", "uncertain", "valueMismatch", nil, "LWARQS"),
    ("mirrorStays", "fill", "readback", "uncertain", "mirrorMismatch", nil, "LWARQS"),
    ("mirrorGone", "fill", "readback", "uncertain", "mirrorMismatch", nil, "LWARQS"),
    ("both", "fill", "readback", "uncertain", "mirrorMismatch", nil, "LWARQS"),
    ("swapped", "fill", "readback", "uncertain", "fieldChanged", nil, "LWARQS"),
    ("vanished", "fill", "readback", "uncertain", "fieldChanged", nil, "LWARQS"),
    ("stays", "fill", "complete", "verified", nil, .notQuit, "LWRQS"),
    ("both ends", "probe", "complete", "untouched", nil, .childrenLeft, "LRQS"),
    ("lateFront", "fill", "complete", "verified", nil, .foreground, "LWRQS"),
    ("latePrompt", "probe", "complete", "untouched", nil, .prompt, "LRQS"),
    ("otherAtEnd", "probe", "complete", "untouched", nil, .otherProcess, "LRQS"),
]
for (fault, mode, stage, setter, failure, end, trace) in rows {
    let w = World(fault)
    let r = chromeTry(options(mode)!, w)
    let good = r.stage == stage && r.setter == setter && r.failure == failure && r.end == end && w.trace == trace
        && r.done == (stage == "complete" && failure == nil && end == nil) && w.writes < 2
        && r.quit == !["stays", "both ends"].contains(fault)
    expect(good, "\(fault) \(mode): \(r) \(w.trace)")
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
expect(list.last == url && list.filter { !$0.hasPrefix("--") } == [url], "url last")
expect(!list.contains("--force-renderer-accessibility") &&
       options("fill", "5", "1", "5", "switch")!.arguments.contains("--force-renderer-accessibility"), "ax switch")
print("policy", rows.count, "bad", bad)
exit(bad == 0 ? 0 : 1)
SWIFT
} > "$dir/a/main.swift"
swiftc -swift-version 5 -o "$dir/a/run" "$dir/a/main.swift"; offline "$dir/a/run"; "$dir/a/run"

{ cat <<'SWIFT'
import Foundation
enum AXError: Int { case success, attributeUnsupported, noValue, failure = -25200 }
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
    return el.a[key].map { (.success, $0) } ?? (.attributeUnsupported, nil)
}
func attr(_ el: AXUIElement, _ key: String) -> AnyObject? { fixtureRead(el, key).1 as AnyObject? }
func str(_ el: AXUIElement, _ key: String) -> String? { attr(el, key) as? String }
func children(_ el: AXUIElement) -> [AXUIElement] { el.kids }
func AXUIElementGetPid(_ el: AXUIElement, _ pid: inout Int32) -> AXError { pid = el.pid; return .success }
func layer0Windows(pid: Int32) -> [Int] { [1] }
func fieldValue(_ el: AXUIElement) -> String? { str(el, "AXValue") }
func labelSources(_ el: AXUIElement) -> [String: String] { str(el, "AXTitle").map { ["title": $0] } ?? [:] }
func valueSettable(_ el: AXUIElement) -> Bool { el.a["fixed"] == nil }
func isSecure(_ el: AXUIElement) -> Bool { str(el, "AXSubrole") == "AXSecureTextField" }
func isVisible(_ el: AXUIElement) -> Bool { el.a["hidden"] == nil }
var setValues = 0
func AXUIElementSetAttributeValue(_ el: AXUIElement, _ key: CFString, _ value: CFString) -> AXError {
    setValues += 1; el.a[key as String] = value as String; return .success
}
struct App { let processIdentifier: Int32 = 7 }
SWIFT
policy
cat <<'SWIFT'
final class Reader {
    let options: ChromeOptions
    let app: App? = App()
    var root: AXUIElement?, field: AXUIElement?, written: AXUIElement?
    var nodes = [[String: Any]](), info = [String: Any]()
    init(_ o: ChromeOptions, _ windows: [AXUIElement]) { options = o; root = AXUIElement("AXApplication", [:], windows) }
    func seconds() -> Double { 1 }
SWIFT
sed -n '/^    private func mine(/,/^    private func descendants(/{ /^    private func descendants(/!p; }' "$src"
cat <<'SWIFT'
}
let url = "http://127.0.0.1:8123/deskhand/" + String(repeating: "a", count: 32)
let options = ChromeOptions(["fill", url, "/p", "5", "1", "5", "attribute"], profileOK: { _ in true })!
var bad = 0
func expect(_ ok: Bool, _ what: String) { if !ok { bad += 1; print("FAIL", what) } }
for fault in ["ok", "none", "secure", "fixed", "hidden", "disabled", "label", "two", "omnibox", "foreign", "file", "blank",
              "settings", "strange", "strangeOther", "dup", "deep", "many"] {
    readsInsideOther = 0
    let input = AXUIElement("AXTextField", ["AXTitle": fault == "label" ? "Other" : "Sample note", "AXValue": "", "AXEnabled": fault != "disabled"])
    if fault == "secure" { input.a["AXSubrole"] = "AXSecureTextField" }
    if ["fixed", "hidden"].contains(fault) { input.a[fault] = true }
    let mirror = AXUIElement("AXGroup", [:], [AXUIElement("AXStaticText", ["AXValue": chromeEmpty])])
    var body = [AXUIElement("AXGroup", [:], fault == "none" ? [] : [input]), mirror]
    if fault == "two" { body.append(AXUIElement("AXTextField", ["AXTitle": "Sample note", "AXValue": ""])) }
    let page = AXUIElement("AXWebArea", ["AXURL": fault == "blank" ? "about:blank" : url], body)
    // Chrome's own address bar is a text field outside the page and must not count.
    var kids = [AXUIElement("AXToolbar", [:], [AXUIElement("AXTextField", ["AXTitle": "Address", "AXValue": "127"])]),
                AXUIElement("AXGroup", [:], [page])]
    let trap = AXUIElement("AXTextField", ["trap": true, "AXValue": "private"])
    if fault == "foreign" { kids.append(AXUIElement("AXWebArea", ["AXURL": URL(string: "https://example.com/a")!], [trap])) }
    if fault == "file" { kids.append(AXUIElement("AXWebArea", ["AXURL": "file:///etc"], [trap])) }
    if fault == "settings" { kids.append(AXUIElement("AXWebArea", ["AXURL": "chrome://settings/"], [trap])) }
    if fault == "strange" { input.pid = 8 }
    if fault == "strangeOther" { trap.pid = 8; kids.insert(trap, at: 0) }
    if fault == "dup" { kids.append(AXUIElement("AXWebArea", ["AXURL": url], [])) }
    // A tree that isn't read to its end can hide a second field or page.
    if fault == "deep" { kids.append((0..<WEB_DEPTH).reduce(AXUIElement("AXGroup")) { inner, _ in AXUIElement("AXGroup", [:], [inner]) }) }
    if fault == "many" { kids += (0..<1500).map { _ in AXUIElement("AXGroup") } }
    let r = Reader(options, [AXUIElement("AXWindow", ["AXTitle": "t"], kids)])
    let v = r.view(record: true)
    let ends: [String: ChromeStop] = ["foreign": .end(.otherPage), "file": .end(.otherPage), "strange": .end(.otherProcess),
                                      "strangeOther": .end(.otherProcess), "deep": .fail("treeCut"), "many": .fail("treeCut")]
    expect(v.stop == ends[fault], "\(fault) stop \(String(describing: v.stop))")
    expect(readsInsideOther == 0, "\(fault) read inside something else")
    if v.stop != nil { continue }
    expect(v.ready == !["none", "two", "blank", "dup"].contains(fault), "\(fault) ready \(v)")
    expect(v.eligible == ["ok", "omnibox", "settings", "dup"].contains(fault), "\(fault) eligible")
    expect(r.nodes.count > 4 && JSONSerialization.isValidJSONObject(["n": r.nodes, "i": r.info]), "\(fault) record")
    if fault == "ok" {
        expect(r.write() && v.value == "" && r.view(record: false).value == "Cedar" && r.view(record: false).same, "write")
        expect(!r.write() && setValues == 1, "second write")
        page.kids = [AXUIElement("AXTextField", ["AXTitle": "Sample note", "AXValue": "Cedar"]), mirror]
        expect(!r.view(record: false).same, "replaced field")
    }
}
print("tree bad", bad)
exit(bad == 0 ? 0 : 1)
SWIFT
} > "$dir/b/main.swift"
swiftc -swift-version 5 -o "$dir/b/run" "$dir/b/main.swift"; offline "$dir/b/run"; "$dir/b/run"

# A windowless app of our own. "stay" ignores the first quit request. "crash"
# starts a child and dies without it.
id=local.synthetics.deskhand4.stand$$
mkdir -p "$dir/Stand.app/Contents/MacOS"
cat > "$dir/Stand.app/Contents/Info.plist" <<X
<?xml version="1.0" encoding="UTF-8"?><plist version="1.0"><dict><key>CFBundleExecutable</key><string>Stand</string>
<key>CFBundleIdentifier</key><string>$id</string><key>CFBundlePackageType</key><string>APPL</string>
<key>LSUIElement</key><true/></dict></plist>
X
cat > "$dir/stand.swift" <<'SWIFT'
import AppKit
final class D: NSObject, NSApplicationDelegate {
    func applicationShouldTerminate(_ s: NSApplication) -> NSApplication.TerminateReply {
        FileManager.default.fileExists(atPath: Bundle.main.bundlePath + "/../stay") ? .terminateCancel : .terminateNow
    }
}
let side = Bundle.main.bundlePath + "/../"
if FileManager.default.fileExists(atPath: side + "crash") {
    let child = Process()
    child.executableURL = URL(fileURLWithPath: "/bin/sleep")
    child.arguments = ["47"]
    try! child.run()
    try! String(child.processIdentifier).write(toFile: side + "child", atomically: true, encoding: .utf8)
    DispatchQueue.main.asyncAfter(deadline: .now() + 2) { _exit(9) }
}
let d = D(); NSApplication.shared.delegate = d
DispatchQueue.main.asyncAfter(deadline: .now() + 60) { exit(0) }
NSApplication.shared.run()
SWIFT
swiftc -swift-version 5 -o "$dir/Stand.app/Contents/MacOS/Stand" "$dir/stand.swift"
offline "$dir/Stand.app/Contents/MacOS/Stand"
codesign --force --sign - "$dir/Stand.app" 2>/dev/null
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
func AXUIElementSetMessagingTimeout(_ el: AXUIElement, _ s: Float) -> AXError { .success }
func AXUIElementSetAttributeValue(_ el: AXUIElement, _ key: CFString, _ value: CFTypeRef) -> AXError { .success }
func AXUIElementGetPid(_ el: AXUIElement, _ pid: inout pid_t) -> AXError { .failure }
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
    sed -e "s#\"/Applications/Google Chrome.app\"#\"$dir/Stand.app\"#" -e "s#\"com.google.Chrome\"#\"$id\"#" -e 's#MacOS/Google Chrome#MacOS/Stand#' \
        -e 's#AXUIElementCreateApplication(pid)#AXUIElement()#' -e 's#CGWindowListCopyWindowInfo(\[.optionOnScreenOnly\], kCGNullWindowID)#standWindows()#' \
        -e 's#answer.put(app)$#answer.put(CommandLine.arguments[1] == "silent" ? nil : app)#'
cat <<'SWIFT'
let fault = CommandLine.arguments[1]
let profile = CommandLine.arguments[2]
guard let o = ChromeOptions(["probe", "http://127.0.0.1:8123/deskhand/" + String(repeating: "a", count: 32),
                             profile, "5", "1", "10", "attribute"], profileOK: chromeProfile) else { print("options"); exit(3) }
private let a = ChromeApp(o)
extension ChromeApp { fileprivate func take(_ app: NSRunningApplication) -> ChromeStop? { bind(app) } }
if fault == "already" {
    // Even if macOS handed back the copy that was already running, never take it.
    let other = NSRunningApplication.runningApplications(withBundleIdentifier: chromeID)[0]
    print("already", a.take(other) == .end(.notNew), a.bound)
    exit(0)
}
if fault == "late" {
    // Someone else's copy starts after our list was taken and is what macOS hands back.
    let p = Process()
    p.executableURL = URL(fileURLWithPath: "/usr/bin/open")
    p.arguments = ["-n", "-g", "-a", chromePath]
    try! p.run()
    p.waitUntilExit()
    sleep(1)
    let other = NSRunningApplication.runningApplications(withBundleIdentifier: chromeID)[0]
    let stop = a.take(other), quit = a.quit()
    print("late", stop.map { "\($0)" } ?? "taken", a.bound, quit.count, kill(other.processIdentifier, 0) == 0)
    exit(0)
}
if fault == "gone" {
    // It dies after the last check, so its children can't be listed any more.
    let stop = a.launch()
    kill(NSRunningApplication.runningApplications(withBundleIdentifier: chromeID)[0].processIdentifier, SIGKILL)
    sleep(1)
    print("gone", stop == nil, a.quit().map { "\($0)" })
    exit(0)
}
let r = chromeTry(o, a)
print(fault, "stage", r.stage, "failure", r.failure ?? "-", "end", r.end?.rawValue ?? "-", "bound", r.bound, "quit", r.quit,
      "others", a.info["others"] ?? "-", "extra", a.info["extraArguments"] ?? "-")
SWIFT
} > "$dir/c/main.swift"
swiftc -swift-version 5 -o "$dir/c/run" "$dir/c/main.swift"
offline "$dir/c/run"
bad=0
expect() {
    rm -rf "$dir/profile-1"; mkdir -m 700 "$dir/profile-1"
    out=$("$dir/c/run" "$1" "$dir/profile-1" 2>&1) || true
    echo "$out"
    printf '%s' "$out" | grep -q "$2" || { echo "FAIL $1"; bad=1; }
}
count() { pgrep -f "^$dir/Stand.app/Contents/MacOS/Stand" | wc -l | tr -d ' '; }
expect real 'stage page failure noWindow end - bound true quit true others 0 extra 0'
[ "$(count)" = 0 ] || { echo 'FAIL left running'; bad=1; }
expect badDisk 'stage launch failure chromeSignature end - bound false quit true'
expect wrongCode 'stage launch failure - end identity bound true quit true'
# Another copy already running stays untouched.
open -n -g -a "$dir/Stand.app"; sleep 1; first=$(pgrep -f "^$dir/Stand.app/Contents/MacOS/Stand")
expect already 'already true false'
expect second 'stage page failure noWindow end - bound true quit true others 1 extra 0'
[ "$(pgrep -f "^$dir/Stand.app/Contents/MacOS/Stand")" = "$first" ] || { echo 'FAIL touched the other copy'; bad=1; }
kill "$first"
touch "$dir/stay"; expect stays 'end notQuit bound true quit false'; rm "$dir/stay"
pid=$(pgrep -f "^$dir/Stand.app/Contents/MacOS/Stand") && kill $pid
# A copy that isn't ours is neither taken nor quit, even if it started after our list.
expect late 'late end(.*notOurs) false 0 true'
pid=$(pgrep -f "^$dir/Stand.app/Contents/MacOS/Stand") && kill $pid || { echo 'FAIL quit a copy that is not ours'; bad=1; }
sleep 1
# macOS reports no app, but our copy did start: find it by its profile and end the kit.
expect silent 'stage launch failure - end launchRefused bound true quit true'
[ "$(count)" = 0 ] || { echo 'FAIL left running after a refused launch'; bad=1; }
touch "$dir/crash"; expect crash 'stage page failure - end exitedEarly bound true quit false'; rm "$dir/crash"
kill "$(cat "$dir/child")" || { echo 'FAIL no child to leave behind'; bad=1; }
expect gone 'gone true .*exitedEarly'
expect promptFirst 'stage launch failure promptOpen end - bound false quit true'
expect nolistFirst 'stage launch failure promptUnreadable end - bound false quit true'
expect promptLater 'end prompt bound true quit true'
expect nolistLater 'end promptUnreadable bound true quit true'
[ "$(count)" = 0 ] || { echo 'FAIL left running after a question'; bad=1; }
mv "$dir/Stand.app" "$dir/Away.app"; expect missing 'stage launch failure - end launchRefused bound false quit false'; mv "$dir/Away.app" "$dir/Stand.app"
mkdir -m 700 "$dir/profile-2"; touch "$dir/profile-2/x"
[ "$("$dir/c/run" used "$dir/profile-2")" = options ] || { echo 'FAIL used profile accepted'; bad=1; }
mkdir -m 755 "$dir/profile-3"; [ "$("$dir/c/run" open "$dir/profile-3")" = options ] || { echo 'FAIL shared profile accepted'; bad=1; }
mkdir -m 700 "$dir/other"; [ "$("$dir/c/run" name "$dir/other")" = options ] || { echo 'FAIL profile name'; bad=1; }
[ $bad = 0 ] && echo PASS
exit $bad
