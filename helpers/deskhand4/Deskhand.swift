// Deskhand: the one process that holds Accessibility and Screen Recording for employee app actions (slice B,
// docs/deskhand.md). Launched only through LaunchServices by synthetics/deskhand.py
// (`open -n -g -W -a Deskhand.app -o OUT --stderr ERR --args ...`), so TCC attributes it to Deskhand.app and never
// to the worker's Python. Every command prints exactly one JSON line and exits; 0 means every check held.
//
// The allow-list below is a second fence: the engine checks the same rules first. Never free-form coordinates,
// main display only via the separate self-test command, never Return in Calculator.
import AppKit
import IOKit
import ApplicationServices
import CoreGraphics
import CryptoKit
import Security
import Foundation

// Monotonic durations only. One command per process. Include interrupted
// typing spans in refusals, without logging keys, labels or field contents.
func ticks() -> UInt64 { DispatchTime.now().uptimeNanoseconds }
let nativeStart = ticks()
var sleepNS: UInt64 = 0
var keySleepNS: UInt64 = 0
var typingNS: UInt64 = 0
var typingStart: UInt64?

func timedSleep(_ micros: useconds_t) {
    let start = ticks()
    usleep(micros)
    let elapsed = ticks() - start
    sleepNS += elapsed
    if typingStart != nil { keySleepNS += elapsed }
}

// MARK: policy (mirrors synthetics/deskhand.py APPS)

struct Policy {
    let labels: Set<String>
    let typeChars: Set<Character>
    let typeMax: Int
    var forms = false   // a browser: only --fields and --capture (docs/forms.md); never --open/--press/--type
}

let POLICIES: [String: Policy] = [
    "com.apple.calculator": Policy(
        labels: ["0", "1", "2", "3", "4", "5", "6", "7", "8", "9", "All Clear", "Clear", "AC", "C"],
        typeChars: Set("0123456789.+-*/=%"), typeMax: 16),
    "com.apple.Safari": Policy(labels: [], typeChars: [], typeMax: 0, forms: true),
    "com.google.Chrome": Policy(labels: [], typeChars: [], typeMax: 0, forms: true),
]

// ANSI virtual key codes (Carbon kVK_*) and whether Shift is held, for every character a policy allows.
let KEYS: [Character: (UInt16, Bool)] = [
    "0": (29, false), "1": (18, false), "2": (19, false), "3": (20, false), "4": (21, false),
    "5": (23, false), "6": (22, false), "7": (26, false), "8": (28, false), "9": (25, false),
    ".": (47, false), "=": (24, false), "-": (27, false), "/": (44, false),
    "+": (24, true), "*": (28, true), "%": (23, true),
]

let OPEN_WAIT = 10.0
let MAX_NODES = 3000
let MAX_DEPTH = 12

enum Exit: Int32 { case ok = 0, usage = 2, notFound = 3, noPermission = 4, refused = 5, failed = 6 }

// One command per process. Even a nested refusal must preserve write history.
enum ValuePhase { case untouched, attempted, verified }
var valuePhase = ValuePhase.untouched

func emit(_ requested: Exit, _ fields: [String: Any] = [:]) -> Never { exit(tell(requested, fields).rawValue) }

/// Prints the report. Only a kept Chrome window lets the program go on after it.
@discardableResult
func tell(_ requested: Exit, _ fields: [String: Any] = [:]) -> Exit {
    var code = requested
    var out = fields
    if CommandLine.arguments.dropFirst().first == "--fixture-fill" {
        switch valuePhase {
        case .untouched:
            out["status"] = "not_attempted"
        case .attempted:
            code = .failed
            out["status"] = "write_uncertain"
        case .verified:
            if code != .ok { code = .failed }
            out["status"] = code == .ok ? "verified" : "acted_then_stopped"
        }
    }
    let end = ticks()
    let typing = typingNS + (typingStart.map { end - $0 } ?? 0)
    out["timing"] = ["native_ms": (end - nativeStart) / 1_000_000,
                     "typing_ms": (typing - keySleepNS) / 1_000_000, "sleep_ms": sleepNS / 1_000_000]
    out["exit"] = Int(code.rawValue)
    let data = (try? JSONSerialization.data(withJSONObject: out, options: [.sortedKeys])) ?? Data("{\"exit\":6}".utf8)
    FileHandle.standardOutput.write(data)
    FileHandle.standardOutput.write(Data("\n".utf8))
    return code
}

func refuse(_ code: Exit, _ reason: String, _ extra: [String: Any] = [:]) -> Never {
    var fields = extra
    fields["reason"] = reason
    emit(code, fields)
}

// MARK: argument and policy checks (pure; covered by --selftest)

func policyFor(_ bundle: String) -> Policy? { POLICIES[bundle] }

func labelAllowed(_ bundle: String, _ label: String) -> Bool { policyFor(bundle)?.labels.contains(label) ?? false }

func textAllowed(_ bundle: String, _ text: String) -> Bool {
    guard let p = policyFor(bundle), !text.isEmpty, text.count <= p.typeMax else { return false }
    return text.allSatisfy { p.typeChars.contains($0) && KEYS[$0] != nil }
}

func outAllowed(_ path: String) -> Bool {
    guard path.hasPrefix("/"), path.hasSuffix(".png"), !path.contains("/../"), !path.contains("/./") else {
        return false
    }
    var isDir: ObjCBool = false
    let parent = (path as NSString).deletingLastPathComponent
    guard FileManager.default.fileExists(atPath: parent, isDirectory: &isDir), isDir.boolValue else { return false }
    var st = stat()
    return lstat(path, &st) != 0   // must not exist, not even as a dangling link
}

/// The display value as the engine compares it: bidi/format marks, spaces and thousands separators removed.
func normalizeDisplay(_ raw: String) -> String {
    let dropped: Set<Unicode.Scalar> = [",", " ", "\u{00A0}", "\u{202F}", "\u{200E}", "\u{200F}", "\u{202A}",
                                        "\u{202B}", "\u{202C}", "\u{202D}", "\u{202E}", "\u{2066}", "\u{2067}",
                                        "\u{2068}", "\u{2069}"]
    var scalars = String.UnicodeScalarView()
    for s in raw.unicodeScalars where !dropped.contains(s) {
        scalars.append(s == "\u{2212}" ? "-" : s)
    }
    return String(scalars)
}

func looksNumeric(_ value: String) -> Bool {
    let v = normalizeDisplay(value)
    guard !v.isEmpty, v.count <= 64 else { return false }
    return v.allSatisfy { "0123456789.-e".contains($0) } && v.contains(where: { $0.isNumber })
}

func pngSize(_ data: Data) -> (Int, Int)? {
    let magic: [UInt8] = [0x89, 0x50, 0x4E, 0x47, 0x0D, 0x0A, 0x1A, 0x0A]
    guard data.count >= 24, Array(data.prefix(8)) == magic else { return nil }
    func be(_ at: Int) -> Int { data[at..<at + 4].reduce(0) { $0 << 8 | Int($1) } }
    return (be(16), be(20))
}

// MARK: form checks (pure; covered by --selftest). docs/forms.md

let FORM_ROLES: Set<String> = ["AXTextField", "AXTextArea", "AXComboBox"]
let FORM_FIELDS_MAX = 20
let FORM_LABEL_MAX = 120
let FORM_TEXT_MAX = 2000
let FORM_HOST_MAX = 253
let FORM_LIST_MAX = 200          // editable elements reported by --fields
let WEB_DEPTH = 40
let WEB_NODES = 6000
// Bidi embedding/override/isolate marks: they make typed text read differently from what was approved.
let BIDI: Set<Unicode.Scalar> = ["\u{202A}", "\u{202B}", "\u{202C}", "\u{202D}", "\u{202E}", "\u{2066}", "\u{2067}",
                                 "\u{2068}", "\u{2069}"]

func isForms(_ bundle: String) -> Bool { policyFor(bundle)?.forms ?? false }

/// A label as compared: whitespace runs as one space, trimmed, then one trailing ":" and a trailing required-mark
/// "*" dropped (in either order), trimmed again. Case and every other character are kept.
func normalizeLabel(_ raw: String) -> String {
    var t = raw.split(whereSeparator: { $0.isWhitespace }).joined(separator: " ")
    for _ in 0..<2 {
        if t.hasSuffix("*") || t.hasSuffix(":") { t = String(t.dropLast()).trimmingCharacters(in: .whitespaces) }
    }
    return t
}

func labelOK(_ label: String) -> Bool {
    guard !normalizeLabel(label).isEmpty, label.count <= FORM_LABEL_MAX else { return false }
    return label.unicodeScalars.allSatisfy { !($0.properties.generalCategory == .control) && !BIDI.contains($0) }
}

/// What may be typed into a field of `role`: at most FORM_TEXT_MAX characters, no control character except a
/// newline, and a newline only in a text area (Return in a text field may submit the form). No bidi marks.
func formTextAllowed(_ text: String, role: String) -> Bool {
    guard FORM_ROLES.contains(role), text.count <= FORM_TEXT_MAX else { return false }
    return text.unicodeScalars.allSatisfy { s in
        if s == "\n" { return role == "AXTextArea" }
        return s.properties.generalCategory != .control && !BIDI.contains(s)
    }
}

func hostOK(_ host: String) -> Bool {
    !host.isEmpty && host.count <= FORM_HOST_MAX
        && host.unicodeScalars.allSatisfy { CharacterSet.alphanumerics.contains($0) || "-.:[]".unicodeScalars.contains($0) }
        && host.unicodeScalars.allSatisfy { $0.isASCII }
}

/// The read-back as compared with what was typed: CRLF and CR as LF (text areas may store either).
func normalizeReadBack(_ value: String) -> String {
    value.replacingOccurrences(of: "\r\n", with: "\n").replacingOccurrences(of: "\r", with: "\n")
}

struct FillField { let label: String; let role: String; let text: String }

/// `--fill BUNDLE --host H (--label L --role R --text T){1,20}`: strictly positional, so a label or text that looks
/// like a flag is still only a label or text.
func parseFill(_ args: [String]) -> (String, [FillField])? {
    guard args.count >= 4, args[0] == "--fill", args[2] == "--host" else { return nil }
    let host = args[3]
    let rest = Array(args.dropFirst(4))
    guard hostOK(host), !rest.isEmpty, rest.count % 6 == 0, rest.count / 6 <= FORM_FIELDS_MAX else { return nil }
    var fields: [FillField] = []
    var seen = Set<String>()
    for i in stride(from: 0, to: rest.count, by: 6) {
        guard rest[i] == "--label", rest[i + 2] == "--role", rest[i + 4] == "--text" else { return nil }
        let f = FillField(label: rest[i + 1], role: rest[i + 3], text: rest[i + 5])
        guard labelOK(f.label), formTextAllowed(f.text, role: f.role) else { return nil }
        guard seen.insert(normalizeLabel(f.label)).inserted else { return nil }   // one entry per label
        fields.append(f)
    }
    return (host, fields)
}

// MARK: app, AX and window helpers

func runningApp(_ bundle: String) -> NSRunningApplication {
    let apps = NSRunningApplication.runningApplications(withBundleIdentifier: bundle).filter { !$0.isTerminated }
    if apps.isEmpty { refuse(.notFound, "not_running") }
    if apps.count > 1 { refuse(.refused, "not_unique_app") }
    return apps[0]
}

func attr(_ el: AXUIElement, _ name: String) -> AnyObject? {
    var value: AnyObject?
    return AXUIElementCopyAttributeValue(el, name as CFString, &value) == .success ? value : nil
}

func str(_ el: AXUIElement, _ name: String) -> String? { attr(el, name) as? String }

func children(_ el: AXUIElement) -> [AXUIElement] { (attr(el, kAXChildrenAttribute) as? [AXUIElement]) ?? [] }

/// Every element under the app's windows, breadth-first, bounded.
func walk(_ app: AXUIElement) -> [AXUIElement] {
    var out: [AXUIElement] = []
    var level = (attr(app, kAXWindowsAttribute) as? [AXUIElement]) ?? []
    var depth = 0
    while !level.isEmpty && depth < MAX_DEPTH && out.count < MAX_NODES {
        out.append(contentsOf: level)
        level = level.flatMap(children)
        depth += 1
    }
    return Array(out.prefix(MAX_NODES))
}

func requireTrust() {
    if !AXIsProcessTrusted() { refuse(.noPermission, "no_accessibility") }
}

func layer0Windows(pid: pid_t) -> [[String: Any]] {
    let opts: CGWindowListOption = [.optionOnScreenOnly, .excludeDesktopElements]
    let list = (CGWindowListCopyWindowInfo(opts, kCGNullWindowID) as? [[String: Any]]) ?? []
    return list.filter {
        ($0[kCGWindowLayer as String] as? Int) == 0 && ($0[kCGWindowOwnerPID as String] as? Int) == Int(pid)
    }
}

// MARK: commands

func preflight() -> Never {
    var row: [String: Any] = ["accessibility": AXIsProcessTrusted(), "screen_recording": CGPreflightScreenCaptureAccess(),
               "fixture_value": true, "value_receipt": true, "post_event": CGPreflightPostEventAccess()]
    if args == ["--preflight", "--passive18"] { row["schema"] = "passive18" }
    emit(.ok, row)
}

func openApp(_ bundle: String) -> Never {
    guard let url = NSWorkspace.shared.urlForApplication(withBundleIdentifier: bundle) else {
        refuse(.notFound, "app_not_installed")
    }
    let config = NSWorkspace.OpenConfiguration()
    config.activates = true
    var opened: NSRunningApplication?
    var failed = false
    NSWorkspace.shared.openApplication(at: url, configuration: config) { app, error in
        opened = app
        failed = error != nil
    }
    let deadline = Date().addingTimeInterval(OPEN_WAIT)
    while Date() < deadline {
        RunLoop.main.run(until: Date().addingTimeInterval(0.1))
        if failed { refuse(.failed, "open_failed") }
        if let app = opened, layer0Windows(pid: app.processIdentifier).count >= 1,
           NSWorkspace.shared.frontmostApplication?.bundleIdentifier == bundle {
            emit(.ok, ["pid": Int(app.processIdentifier), "windows": layer0Windows(pid: app.processIdentifier).count])
        }
    }
    refuse(.failed, "open_timeout")
}

func buttons(_ app: AXUIElement, label: String) -> [AXUIElement] {
    walk(app).filter { el in
        guard str(el, kAXRoleAttribute) == (kAXButtonRole as String) else { return false }
        let desc = str(el, kAXDescriptionAttribute) ?? ""
        return desc == label || (desc.isEmpty && str(el, kAXTitleAttribute) == label)
    }
}

func press(_ bundle: String, _ label: String) -> Never {
    guard labelAllowed(bundle, label) else { refuse(.usage, "label_not_allowed") }
    requireTrust()
    let app = runningApp(bundle)
    let found = buttons(AXUIElementCreateApplication(app.processIdentifier), label: label)
    if found.isEmpty { refuse(.notFound, "no_such_button") }
    if found.count > 1 { refuse(.refused, "not_unique_button", ["count": found.count]) }
    if (attr(found[0], kAXEnabledAttribute) as? Bool) == false { refuse(.refused, "button_disabled") }
    guard AXUIElementPerformAction(found[0], kAXPressAction as CFString) == .success else {
        refuse(.failed, "press_failed")
    }
    emit(.ok, ["pressed": true])
}

/// The checks David asked for before every keystroke (event-d0455adf): the allow-listed app is frontmost, its
/// focused window is its own, and the focused element is not a secure (password) field.
func typingTargetOK(_ bundle: String, _ app: NSRunningApplication) -> String? {
    guard NSWorkspace.shared.frontmostApplication?.processIdentifier == app.processIdentifier,
          NSWorkspace.shared.frontmostApplication?.bundleIdentifier == bundle else { return "not_frontmost" }
    let ax = AXUIElementCreateApplication(app.processIdentifier)
    guard attr(ax, kAXFocusedWindowAttribute) != nil else { return "no_focused_window" }
    if let focused = attr(ax, kAXFocusedUIElementAttribute) {
        let el = focused as! AXUIElement
        let secure = kAXSecureTextFieldSubrole as String
        if str(el, kAXRoleAttribute) == secure || str(el, kAXSubroleAttribute) == secure { return "secure_field" }
    }
    return nil
}

#if false // No key posting in this release. Extracted fake regressions only.
func type(_ bundle: String, _ text: String) -> Never {
    guard textAllowed(bundle, text) else { refuse(.usage, "text_not_allowed") }
    requireTrust()
    if !CGPreflightPostEventAccess() { refuse(.noPermission, "no_post_event") }
    let app = runningApp(bundle)
    let source = CGEventSource(stateID: .hidSystemState)
    var typed = 0
    for ch in text {
        if let why = typingTargetOK(bundle, app) { refuse(.refused, why, ["typed": typed]) }
        guard let (code, shift) = KEYS[ch],
              let down = CGEvent(keyboardEventSource: source, virtualKey: code, keyDown: true),
              let up = CGEvent(keyboardEventSource: source, virtualKey: code, keyDown: false) else {
            refuse(.failed, "event_failed", ["typed": typed])
        }
        let units = Array(String(ch).utf16)
        for event in [down, up] {
            event.flags = shift ? .maskShift : []
            event.keyboardSetUnicodeString(stringLength: units.count, unicodeString: units)
        }
        down.post(tap: .cghidEventTap)
        usleep(20_000)
        up.post(tap: .cghidEventTap)
        usleep(40_000)
        typed += 1
    }
    emit(.ok, ["typed": typed])
}
#endif

func read(_ bundle: String) -> Never {
    requireTrust()
    let app = runningApp(bundle)
    let texts = walk(AXUIElementCreateApplication(app.processIdentifier)).filter {
        str($0, kAXRoleAttribute) == (kAXStaticTextRole as String)
    }
    let numeric = texts.compactMap { str($0, kAXValueAttribute) }.filter(looksNumeric)
    if numeric.count != 1 { refuse(.refused, "display_not_unique", ["candidates": numeric.count]) }
    emit(.ok, ["value": normalizeDisplay(numeric[0])])
}

func dump(_ bundle: String) -> Never {
    // Phase A only: button names and roles, and the numeric static texts (Calculator's display), nothing else.
    requireTrust()
    let app = runningApp(bundle)
    var items: [[String: String]] = []
    for el in walk(AXUIElementCreateApplication(app.processIdentifier)) {
        let role = str(el, kAXRoleAttribute) ?? ""
        if role == (kAXButtonRole as String) {
            items.append(["role": role, "description": str(el, kAXDescriptionAttribute) ?? "",
                          "title": str(el, kAXTitleAttribute) ?? ""])
        } else if role == (kAXStaticTextRole as String), let v = str(el, kAXValueAttribute), looksNumeric(v) {
            items.append(["role": role, "value": normalizeDisplay(v)])
        }
    }
    emit(.ok, ["items": items])
}

enum CaptureTarget {
    case window(Int, pid_t)
    case mainDisplay

    func arguments(_ out: String) -> [String] {
        switch self {
        case .window(let id, _): return ["-x", "-o", "-t", "png", "-l", String(id), out]
        case .mainDisplay: return ["-x", "-m", "-t", "png", out]
        }
    }
}

func capture(_ bundle: String?, _ out: String) -> Never {
    guard outAllowed(out) else { refuse(.usage, "out_not_allowed") }
    if !CGPreflightScreenCaptureAccess() { refuse(.noPermission, "no_screen_recording") }
    let target: CaptureTarget
    if let bundle = bundle {
        let app = runningApp(bundle)
        var windows = layer0Windows(pid: app.processIdentifier)
        if isForms(bundle) {
            // A browser may have several windows: take its front one (the list is front to back), and only while the
            // browser itself is frontmost, so the page just filled is the one captured.
            guard NSWorkspace.shared.frontmostApplication?.processIdentifier == app.processIdentifier else {
                refuse(.refused, "not_frontmost")
            }
            windows = Array(windows.prefix(1))
        }
        if windows.count != 1 { refuse(.refused, "window_not_unique", ["windows": windows.count]) }
        guard let number = windows[0][kCGWindowNumber as String] as? Int else { refuse(.failed, "no_window_number") }
        target = .window(number, app.processIdentifier)
    } else {
        target = .mainDisplay
    }
    let task = Process()
    task.executableURL = URL(fileURLWithPath: "/usr/sbin/screencapture")
    task.arguments = target.arguments(out)
    task.standardInput = FileHandle.nullDevice
    task.standardOutput = FileHandle.nullDevice
    task.standardError = FileHandle.nullDevice
    if bundle == nil && hardwareIdle() < 60 { refuse(.refused, "not_idle") }
    do { try task.run() } catch { refuse(.failed, "capture_failed") }
    task.waitUntilExit()
    var st = stat()
    guard task.terminationStatus == 0, lstat(out, &st) == 0, (st.st_mode & S_IFMT) == S_IFREG,
          let data = FileManager.default.contents(atPath: out), let size = pngSize(data) else {
        refuse(.failed, "capture_failed")
    }
    let sha = SHA256.hash(data: data).map { String(format: "%02x", $0) }.joined()
    var result: [String: Any] = ["path": out, "sha256": sha, "width": size.0, "height": size.1]
    switch target {
    case .window(let id, let pid):
        result["window_id"] = id
        result["pid"] = Int(pid)
    case .mainDisplay:
        result["display"] = "main"
    }
    emit(.ok, result)
}

// MARK: forms (browsers): --fields, --fill. docs/forms.md

/// Chrome builds a page's AX tree only after an assistive client says it listens. AXManualAccessibility is
/// Chromium's own switch for that and has no other visible effect, so it is set and left on. Safari needs nothing.
func enableWebAX(_ bundle: String, _ app: NSRunningApplication) {
    guard bundle == "com.google.Chrome" else { return }
    let el = AXUIElementCreateApplication(app.processIdentifier)
    if (attr(el, "AXManualAccessibility") as? Bool) != true {
        AXUIElementSetAttributeValue(el, "AXManualAccessibility" as CFString, kCFBooleanTrue)
    }
}

/// The browser must be frontmost with a focused window; returns that window.
func frontWindow(_ bundle: String, _ app: NSRunningApplication) -> AXUIElement {
    guard NSWorkspace.shared.frontmostApplication?.processIdentifier == app.processIdentifier else {
        refuse(.refused, "not_frontmost")
    }
    guard let w = attr(AXUIElementCreateApplication(app.processIdentifier), kAXFocusedWindowAttribute) else {
        refuse(.refused, "no_focused_window")
    }
    return (w as! AXUIElement)
}

/// The focused window's top web area (the front tab's page), breadth-first.
func topWebArea(_ window: AXUIElement) -> AXUIElement? {
    var level = [window]
    var depth = 0
    var seen = 0
    while !level.isEmpty && depth < WEB_DEPTH && seen < WEB_NODES {
        for el in level where str(el, kAXRoleAttribute) == "AXWebArea" { return el }
        seen += level.count
        level = level.flatMap(children)
        depth += 1
    }
    return nil
}

func pageHost(_ web: AXUIElement) -> String? {
    if let url = attr(web, "AXURL") as? URL { return url.host }
    if let text = attr(web, "AXURL") as? String { return URL(string: text)?.host }
    return nil
}

/// Every element under the web area (nested frames included), bounded.
func webElements(_ web: AXUIElement) -> [AXUIElement] {
    var out: [AXUIElement] = []
    var level = children(web)
    var depth = 0
    while !level.isEmpty && depth < WEB_DEPTH && out.count < WEB_NODES {
        out.append(contentsOf: level)
        level = level.flatMap(children)
        depth += 1
    }
    return Array(out.prefix(WEB_NODES))
}

/// How an attribute is read. `attr` can't tell a failed read from a missing value; ChromeLook counts the failed ones.
typealias AXRead = (AXUIElement, String) -> AnyObject?

func isSecure(_ el: AXUIElement, _ read: AXRead = attr) -> Bool {
    let secure = kAXSecureTextFieldSubrole as String
    return read(el, kAXRoleAttribute) as? String == secure || read(el, kAXSubroleAttribute) as? String == secure
}

func isVisible(_ el: AXUIElement) -> Bool {
    guard let raw = attr(el, kAXSizeAttribute) else { return false }
    var size = CGSize.zero
    guard AXValueGetValue(raw as! AXValue, .cgSize, &size) else { return false }
    return size.width >= 2 && size.height >= 2
}

/// Where an element is on the screen. nil: can't tell.
func elementBox(_ el: AXUIElement) -> CGRect? {
    guard let at = attr(el, kAXPositionAttribute), CFGetTypeID(at) == AXValueGetTypeID(),
          let wide = attr(el, kAXSizeAttribute), CFGetTypeID(wide) == AXValueGetTypeID() else { return nil }
    var point = CGPoint.zero, size = CGSize.zero
    guard AXValueGetValue(at as! AXValue, .cgPoint, &point), AXValueGetValue(wide as! AXValue, .cgSize, &size),
          [point.x, point.y, size.width, size.height].allSatisfy({ $0.isFinite && abs($0) < 1e6 }),
          size.width >= 0, size.height >= 0 else { return nil }
    return CGRect(origin: point, size: size)
}

/// A label element's text: its own value, title or description, else its static-text children's values joined
/// (WebKit exposes a <label> as a group of static texts).
func elementText(_ el: AXUIElement, _ read: AXRead = attr) -> String? {
    for name in [kAXValueAttribute, kAXTitleAttribute, kAXDescriptionAttribute] {
        if let t = read(el, name) as? String, !normalizeLabel(t).isEmpty { return t }
    }
    let kids = (read(el, kAXChildrenAttribute) as? [AXUIElement]) ?? []
    let parts = kids.prefix(20).compactMap { kid -> String? in
        read(kid, kAXRoleAttribute) as? String == (kAXStaticTextRole as String) ? read(kid, kAXValueAttribute) as? String : nil
    }
    return parts.isEmpty ? nil : parts.joined(separator: " ")
}

/// The label sources of one editable element, each normalized; empty ones dropped.
func labelSources(_ el: AXUIElement, _ read: AXRead = attr) -> [String: String] {
    var out: [String: String] = [:]
    if let t = read(el, kAXTitleAttribute) as? String { out["title"] = t }
    if let d = read(el, kAXDescriptionAttribute) as? String { out["description"] = d }
    if let p = read(el, kAXPlaceholderValueAttribute) as? String { out["placeholder"] = p }
    if let raw = read(el, kAXTitleUIElementAttribute) {
        let te = raw as! AXUIElement
        if let v = elementText(te, read) { out["title_element"] = v }
    }
    return out.mapValues { normalizeLabel(String($0.prefix(FORM_LABEL_MAX * 2))) }.filter { !$0.value.isEmpty }
}

struct Page {
    let host: String
    let editable: [AXUIElement]       // FORM_ROLES, visible or not
    let secureVisible: Int
    let secureHidden: Int
}

func readPage(_ bundle: String, _ app: NSRunningApplication) -> Page {
    enableWebAX(bundle, app)
    var web: AXUIElement?
    var elements: [AXUIElement] = []
    for _ in 0..<6 {   // a freshly enabled Chrome tree takes a moment to build
        web = topWebArea(frontWindow(bundle, app))
        if let w = web { elements = webElements(w) }
        if !elements.isEmpty { break }
        timedSleep(500_000)
    }
    guard let area = web else { refuse(.notFound, "no_page") }
    guard let host = pageHost(area), hostOK(host) else { refuse(.refused, "no_host") }
    var editable: [AXUIElement] = []
    var secureVisible = 0, secureHidden = 0
    for el in elements {
        if isSecure(el) {
            if isVisible(el) { secureVisible += 1 } else { secureHidden += 1 }
        } else if let role = str(el, kAXRoleAttribute), FORM_ROLES.contains(role) {
            editable.append(el)
        }
    }
    return Page(host: host, editable: editable, secureVisible: secureVisible, secureHidden: secureHidden)
}

func usable(_ el: AXUIElement) -> Bool { isVisible(el) && (attr(el, kAXEnabledAttribute) as? Bool) != false }

/// The usable editable elements whose normalized label sources include `label` (normalized).
func matches(_ page: Page, _ label: String) -> [AXUIElement] {
    let want = normalizeLabel(label)
    return page.editable.filter { usable($0) && labelSources($0).values.contains(want) }
}

func fields(_ bundle: String) -> Never {
    requireTrust()
    let app = runningApp(bundle)
    let page = readPage(bundle, app)
    var items: [[String: Any]] = []
    for el in page.editable.prefix(FORM_LIST_MAX) {
        let value = str(el, kAXValueAttribute) ?? ""
        items.append(["role": str(el, kAXRoleAttribute) ?? "", "subrole": str(el, kAXSubroleAttribute) ?? "",
                      "labels": labelSources(el), "visible": isVisible(el),
                      "enabled": (attr(el, kAXEnabledAttribute) as? Bool) != false, "value_len": value.count])
    }
    emit(.ok, ["host": page.host, "fields": items, "more": max(0, page.editable.count - FORM_LIST_MAX),
               "secure_visible": page.secureVisible, "secure_hidden": page.secureHidden])
}

#if false // No key posting in this release. Extracted fake regressions only.
func post(_ source: CGEventSource?, tap: CGEventTapLocation, key: UInt16, flags: CGEventFlags = [], text: String? = nil) -> Bool {
    guard let down = CGEvent(keyboardEventSource: source, virtualKey: key, keyDown: true),
          let up = CGEvent(keyboardEventSource: source, virtualKey: key, keyDown: false) else { return false }
    for event in [down, up] {
        if let t = text {
            let units = Array(t.utf16)
            event.keyboardSetUnicodeString(stringLength: units.count, unicodeString: units)
        }
    }
    // Command belongs to A-down only. Finish with neutral A-up even if
    // the next fixture check refuses. Never check or exit mid-pair.
    down.flags = flags
    up.flags = []
    down.post(tap: tap)
    timedSleep(8_000)
    up.post(tap: tap)
    timedSleep(8_000)
    return true
}
#endif

/// Before every key: the checks Deskhand's --type makes, and the focus is still on the field being filled.
func fillTargetOK(_ bundle: String, _ app: NSRunningApplication, _ target: AXUIElement) -> String? {
    if let why = typingTargetOK(bundle, app) { return why }
    guard let raw = attr(AXUIElementCreateApplication(app.processIdentifier), kAXFocusedUIElementAttribute),
          CFEqual(raw, target) else { return "focus_moved" }
    return nil
}

#if false // No key posting in this release. Extracted fake regressions only.
func fill(_ bundle: String, _ host: String, _ plan: [FillField], verify: ((AXUIElement, FixturePoint) -> Void)? = nil) -> Never {
    requireTrust()
    if !CGPreflightPostEventAccess() { refuse(.noPermission, "no_post_event") }
    let app = runningApp(bundle)
    let fixture = verify != nil
    let tap: CGEventTapLocation = fixture ? .cgSessionEventTap : .cghidEventTap
    let source = CGEventSource(stateID: fixture ? .privateState : .hidSystemState)
    if fixture {
        guard let isolated = source else { refuse(.failed, "event_failed") }
        isolated.localEventsSuppressionInterval = 0
    }
    var done: [[String: Any]] = []
    for (index, field) in plan.enumerated() {
        func stop(_ code: Exit, _ why: String, _ extra: [String: Any] = [:]) -> Never {
            var fields = extra
            fields["field"] = index
            fields["done"] = done
            refuse(code, why, fields)
        }
        let page = readPage(bundle, app)        // re-read for every field: the page may have changed
        if page.host != host { stop(.refused, "host_changed") }
        if page.secureVisible > 0 { stop(.refused, "password_page") }
        let found = matches(page, field.label)
        if found.isEmpty { stop(.notFound, "no_such_field") }
        if found.count > 1 { stop(.refused, "not_unique_field", ["count": found.count]) }
        let target = found[0]
        guard str(target, kAXRoleAttribute) == field.role else { stop(.refused, "role_changed") }
        verify?(target, .beforeFocus)
        let prior = str(target, kAXValueAttribute) ?? ""
        AXUIElementSetAttributeValue(target, kAXFocusedAttribute as CFString, kCFBooleanTrue)
        timedSleep(150_000)
        verify?(target, .afterFocus)
        if let why = fillTargetOK(bundle, app, target) { stop(.refused, why == "focus_moved" ? "focus_failed" : why) }
        typingStart = ticks()
        // Select the field's text (Cmd-A inside a focused field), then type over it; an empty value deletes it.
        guard post(source, tap: tap, key: 0, flags: .maskCommand) else { stop(.failed, "event_failed") }
        var typed = 0
        if field.text.isEmpty {
            if !prior.isEmpty {
                verify?(target, .afterCommandA)
                if let why = fillTargetOK(bundle, app, target) { stop(.refused, why, ["typed": typed]) }
                guard post(source, tap: tap, key: 51) else { stop(.failed, "event_failed") }
            }
        } else {
            for ch in field.text {
                verify?(target, .beforeKey(typed))
                if let why = fillTargetOK(bundle, app, target) { stop(.refused, why, ["typed": typed]) }
                let ok = ch == "\n" ? post(source, tap: tap, key: 36) : post(source, tap: tap, key: 0, text: String(ch))
                guard ok else { stop(.failed, "event_failed", ["typed": typed]) }
                typed += 1
            }
        }
        if let start = typingStart { typingNS += ticks() - start }
        typingStart = nil
        timedSleep(150_000)
        verify?(target, .readback)
        let after = normalizeReadBack(str(target, kAXValueAttribute) ?? "")
        if after != normalizeReadBack(field.text) {
            stop(.failed, "value_mismatch", ["typed": typed, "read_len": after.count])
        }
        done.append(["label": field.label, "role": field.role, "typed": typed, "prior_len": prior.count,
                     "replaced": !prior.isEmpty && normalizeReadBack(prior) != normalizeReadBack(field.text),
                     "read_back_ok": true])
    }
    emit(.ok, ["host": host, "fields": done])
}
#endif

// MARK: fixed Safari self-test. Never accept a caller-selected label, payload or arbitrary host.
func fixtureURL(_ url: String) -> Bool {
    guard url.range(of: #"\Ahttp://127\.0\.0\.1:[1-9][0-9]{3,4}/deskhand/[0-9a-f]{32}\z"#,
                    options: .regularExpression) != nil,
          let port = URL(string: url)?.port else { return false }
    return (1024...65535).contains(port)
}

// Preserve fixtureSafe's predicate order and report only the first failed input.
func fixtureFailure(_ expected: String, _ actual: String, _ sameWindow: Bool, _ sameWeb: Bool,
                    _ sameTarget: Bool, _ idle: Double) -> String? {
    guard fixtureURL(expected) && actual == expected else { return "url" }
    guard sameWindow else { return "window" }
    guard sameWeb else { return "web_area" }
    guard sameTarget else { return "prior_target" }
    guard idle >= 60 else { return "hardware_idle" }
    return nil
}

enum FixturePoint {
    case initial, beforePress, afterPress, beforeFocus, afterFocus, afterCommandA, beforeKey(Int), readback

    func diagnostic(_ input: String) -> [String: Any] {
        let point: String
        var fields: [String: Any] = ["fixture_input": input]
        switch self {
        case .initial: point = "initial"
        case .beforePress: point = "before_press"
        case .afterPress: point = "after_press"
        case .beforeFocus: point = "before_focus"
        case .afterFocus: point = "after_focus"
        case .afterCommandA, .beforeKey(0): point = "after_cmd_a"
        case .beforeKey(let index):
            point = "before_key"
            fields["key_index"] = index
        case .readback: point = "readback"
        }
        fields["fixture_point"] = point
        return fields
    }
}

func hardwareIdle() -> Double {
    let service = IOServiceGetMatchingService(0, IOServiceMatching("IOHIDSystem"))
    guard service != 0 else { return -1 }
    defer { IOObjectRelease(service) }
    guard let value = IORegistryEntryCreateCFProperty(service, "HIDIdleTime" as CFString, nil, 0)?
        .takeRetainedValue() as? NSNumber else { return -1 }
    return value.doubleValue / 1e9
}

// Unlike general inspection, never treat a failed read as evidence of absence.
enum FixtureError: Error { case unreadable }

func fixtureHit<Node>(_ area: Node, _ clicking: Bool,
                      read: (Node, String) -> (AXError, Any?),
                      visible: (Node) -> Bool) throws -> Node? {
    func optional<T>(_ node: Node, _ key: String, _: T.Type) throws -> T? {
        let (status, raw) = read(node, key)
        if status == .attributeUnsupported || status == .noValue { return nil }
        guard status == .success, let value = raw as? T else { throw FixtureError.unreadable }
        return value
    }
    func descendants(_ node: Node, required: Bool) throws -> [Node] {
        if let nodes = try optional(node, kAXChildrenAttribute, [Node].self) { return nodes }
        if required { throw FixtureError.unreadable }
        return []
    }
    let wanted = clicking ? "Reveal sample" : "Sample note"
    let role = clicking ? "AXButton" : "AXTextField"
    var pending = try descendants(area, required: true)
    var count = 0
    var hit: Node?
    while let el = pending.popLast() {
        count += 1
        guard count <= 64, let kind = try optional(el, kAXRoleAttribute, String.self),
              try optional(el, kAXSubroleAttribute, String.self) != kAXSecureTextFieldSubrole else { return nil }
        if kind == role || kind == "AXStaticText" {
            var keys = [kAXTitleAttribute, kAXDescriptionAttribute]
            if kind == role {
                // The fixture uses inline names only; never dereference a linked label.
                guard hit == nil, visible(el),
                      try optional(el, kAXEnabledAttribute, Bool.self) == true,
                      try optional(el, kAXTitleUIElementAttribute, Any.self) == nil else { return nil }
                keys.append(kAXPlaceholderValueAttribute)
                hit = el
            } else {
                keys.append(kAXValueAttribute)
            }
            let labels = try keys.compactMap { try optional(el, $0, String.self) }
                .map(normalizeLabel).filter { !$0.isEmpty }
            guard !labels.isEmpty, labels.allSatisfy({ $0 == wanted }) else { return nil }
        } else if kind != "AXGroup" { return nil }
        pending += try descendants(el, required: kind == "AXGroup")
    }
    return hit
}

func fixtureRead(_ el: AXUIElement, _ key: String) -> (AXError, Any?) {
    var raw: AnyObject?
    let status = AXUIElementCopyAttributeValue(el, key as CFString, &raw)
    if status == .success, key == kAXChildrenAttribute {
        guard let list = raw as? [AnyObject],
              list.allSatisfy({ CFGetTypeID($0) == AXUIElementGetTypeID() })
        else { return (.failure, nil) }
    }
    if status == .success, [kAXFocusedUIElementAttribute, kAXParentAttribute].contains(key) {
        guard let one = raw, CFGetTypeID(one) == AXUIElementGetTypeID() else { return (.failure, nil) }
    }
    if status == .success, key == kAXEnabledAttribute {
        guard let flag = raw, CFGetTypeID(flag) == CFBooleanGetTypeID() else { return (.failure, nil) }
    }
    return (status, raw)
}

func fixtureVisible(_ el: AXUIElement) -> Bool {
    guard let raw = attr(el, kAXSizeAttribute), CFGetTypeID(raw) == AXValueGetTypeID() else { return false }
    var size = CGSize.zero
    return AXValueGetValue(raw as! AXValue, .cgSize, &size) && size.width >= 2 && size.height >= 2
}

// Require the entire tiny fixture tree, not a prefix or a first hit. Refuse frames,
// extra controls and login prompts. Only an empty landing button OR the revealed input.
struct Fixture {
    let url: String
    let app: NSRunningApplication
    let window, web: AXUIElement
    let clicking: Bool

    func check(_ point: FixturePoint, _ prior: AXUIElement? = nil) -> AXUIElement {
        let current = frontWindow("com.apple.Safari", app)
        guard let area = topWebArea(current) else { refuse(.refused, "fixture_changed", point.diagnostic("missing_web_area")) }
        guard let hit = try? fixtureHit(area, clicking, read: fixtureRead, visible: fixtureVisible)
        else { refuse(.refused, "bad_tree") }
        let (status, raw) = fixtureRead(area, "AXURL")
        guard status == .success else { refuse(.refused, "no_url") }
        let actual = (raw as? URL)?.absoluteString ?? raw as? String ?? ""
        let same = prior.map { CFEqual($0, hit) } ?? true
        let last = frontWindow("com.apple.Safari", app)
        guard let lastArea = topWebArea(last) else {
            refuse(.refused, "fixture_changed", point.diagnostic("missing_web_area"))
        }
        if let input = fixtureFailure(url, actual, CFEqual(window, current) && CFEqual(window, last),
                                      CFEqual(web, area) && CFEqual(web, lastArea), same, hardwareIdle()) {
            refuse(.refused, "fixture_changed", point.diagnostic(input))
        }
        return hit
    }
}

// Only the fixed fixture uses this setter. Other non-key commands remain available.
func valueQuiet() -> Bool {
    guard let anyEvent = CGEventType(rawValue: UInt32.max) else { return false }
    let age = hardwareIdle()
    let hid = CGEventSource.secondsSinceLastEventType(.hidSystemState, eventType: anyEvent)
    // Ignore only two bits that are no held key: non-coalesced (0x100) describes movement events, and 0x20000000 is on every event
    // that a program made and can stay set long after it. Input itself, real or made, still counts through the ages.
    let flags = CGEventSource.flagsState(.hidSystemState).rawValue |
        CGEventSource.flagsState(.combinedSessionState).rawValue
    // Also nothing since this program started: 60 s alone would let input between two checks pass once it is old enough.
    let wanted = max(60, Double(ticks() - nativeStart) / 1e9)
    return age.isFinite && age >= wanted && hid.isFinite && hid >= wanted && flags & ~0x20000100 == 0
}

func valueSettable(_ target: AXUIElement) -> Bool {
    var writable = DarwinBoolean(false)
    return AXUIElementIsAttributeSettable(target, kAXValueAttribute as CFString, &writable) == .success &&
        writable.boolValue
}

func fieldValue(_ target: AXUIElement) -> String? {
    str(target, kAXValueAttribute)
}

func valueWrite(_ target: AXUIElement) -> Bool {
    AXUIElementSetAttributeValue(target, kAXValueAttribute as CFString, "Cedar" as CFString) == .success
}

func fixtureStep(_ url: String, _ click: Bool) -> Never {
    guard fixtureURL(url) else { refuse(.usage, "not_fixture") }
    requireTrust()
    let bundle = "com.apple.Safari"
    let app = runningApp(bundle)
    let window = frontWindow(bundle, app)
    // Only wait for first exposure on click. Never replace a candidate,
    // repeat an action, or poll past a failed Fixture.check.
    var candidate = topWebArea(window)
    if click {
        for _ in 0..<5 {
            if candidate != nil { break }
            timedSleep(500_000)
            guard hardwareIdle() >= 60 else { refuse(.refused, "not_idle") }
            let current = frontWindow(bundle, app)
            guard CFEqual(window, current) else {
                refuse(.refused, "fixture_changed", FixturePoint.initial.diagnostic("window"))
            }
            candidate = topWebArea(current)
        }
    }
    guard let area = candidate else { refuse(.refused, "no_page") }
    let fixture = Fixture(url: url, app: app, window: window, web: area, clicking: click)
    let target = fixture.check(.initial)
    if click {
        _ = fixture.check(.beforePress, target)
        guard AXUIElementPerformAction(target, kAXPressAction as CFString) == .success else {
            refuse(.failed, "press_uncertain")
        }
        timedSleep(400_000)
        _ = Fixture(url: url, app: app, window: window, web: area, clicking: false).check(.afterPress)
        emit(.ok, ["revealed": true])
    }
    // Reveal focuses the field. Never send keys or try to repair focus.
    guard CGPreflightPostEventAccess() else { refuse(.noPermission, "no_post_event") }
    func verifyValue(_ point: FixturePoint) {
        _ = fixture.check(point, target)
        if let why = fillTargetOK(bundle, app, target) { refuse(.refused, why) }
    }
    verifyValue(.afterFocus)
    guard valueSettable(target) else { refuse(.refused, "not_settable") }
    guard fieldValue(target) == "" else { refuse(.refused, "not_empty") }
    verifyValue(.afterFocus)
    guard valueQuiet() else { refuse(.refused, "not_idle") }
    valuePhase = .attempted
    guard valueWrite(target) else { refuse(.failed, "write_uncertain") }
    verifyValue(.readback)
    guard valueQuiet() else { refuse(.refused, "not_idle") }
    guard fieldValue(target) == "Cedar" else { refuse(.failed, "value_mismatch") }
    valuePhase = .verified
    verifyValue(.readback)
    guard valueQuiet() else { refuse(.refused, "not_idle") }
    emit(.ok, ["fields": [["method": "AXValue", "read_back_ok": true]]])
}

// MARK: self-test (no AX, no events, no screen): the build script runs it

func selftest() -> Never {
    var checks = 0
    func expect(_ ok: Bool, _ what: String) {
        checks += 1
        if !ok { refuse(.failed, "selftest_failed", ["check": what]) }
    }
    let url = "http://127.0.0.1:50123/deskhand/" + String(repeating: "a", count: 32)
    // Valid hit visited first, then a sibling that could hide a second control.
    func dispatches(_ node: Int, _ key: String, _ failure: AXError, _ raw: Any? = nil) -> Int {
        var sent = 0
        func read(_ n: Int, _ k: String) -> (AXError, Any?) {
            if n == node && k == key { return (failure, raw) }
            switch k {
            case kAXChildrenAttribute:
                if n == 0 { return (.success, [1, 2]) }
                if n == 1 { return (.success, [Int]()) }
            case kAXRoleAttribute: return (.success, n == 1 ? "AXGroup" : "AXButton")
            case kAXEnabledAttribute: return (.success, true)
            case kAXTitleAttribute: return (.success, "Reveal sample")
            default: break
            }
            return (.attributeUnsupported, nil)
        }
        if let _ = try? fixtureHit(0, true, read: read, visible: { _ in true }) { sent += 1 }
        return sent
    }
    expect(dispatches(2, "AXSubrole", .noValue) == 1, "optional leaf")
    expect(dispatches(1, "AXChildren", .cannotComplete) == 0, "sibling timeout")
    expect(dispatches(1, "AXChildren", .noValue) == 0, "missing group")
    expect(dispatches(2, "AXSubrole", .invalidUIElement) == 0, "security read")
    expect(dispatches(2, "AXSubrole", .success, 5) == 0, "security type")
    expect(dispatches(2, "AXSubrole", .success, "AXSecureTextField") == 0, "secure control")
    expect(dispatches(1, "AXChildren", .success, [2]) == 0, "duplicate")
    expect(dispatches(1, "AXRole", .success, "AXWebArea") == 0, "nested area")
    expect(dispatches(2, "AXDescription", .cannotComplete) == 0, "label timeout")
    expect(fixtureURL(url), "fixture")
    for bad in [url + "?next", url + "#x", url + "/login", url + "\n",
                url.replacingOccurrences(of: "50123", with: "0"),
                url.replacingOccurrences(of: ":50123", with: ":50123@evil.com"),
                url.replacingOccurrences(of: "127.0.0.1", with: "127.0.0.1.example")] {
        expect(!fixtureURL(bad), "strict URL")
    }
    expect(FixturePoint.beforeKey(0).diagnostic("window")["fixture_point"] as? String == "after_cmd_a",
           "first key shares Cmd-A check")
    let later = FixturePoint.beforeKey(4).diagnostic("hardware_idle")
    expect(later["fixture_input"] as? String == "hardware_idle" &&
           later["fixture_point"] as? String == "before_key" && later["key_index"] as? Int == 4, "later key")
    expect(fixtureFailure(url, url, true, true, true, 60) == nil, "ready")
    expect(fixtureFailure(url, url+"x", true, true, true, 60) == "url", "navigation")
    expect(fixtureFailure(url, url, false, true, true, 60) == "window", "window")
    expect(fixtureFailure(url, url, true, false, true, 60) == "web_area", "tab")
    expect(fixtureFailure(url, url, true, true, false, 60) == "prior_target", "target")
    expect(fixtureFailure(url, url, true, true, true, 59) == "hardware_idle", "activity")
    expect(fixtureFailure(url, url, true, true, true, .nan) == "hardware_idle", "invalid idle")
    expect(fixtureFailure(url, url, false, false, false, -1) == "window", "first failure")
    expect(fixtureFailure("", "", true, true, true, 60) == "url", "invalid URL")
    let calc = "com.apple.calculator"
    expect(policyFor("com.apple.Terminal") == nil, "terminal not allowed")
    expect(labelAllowed(calc, "7") && labelAllowed(calc, "All Clear"), "labels allowed")
    expect(!labelAllowed(calc, "all clear") && !labelAllowed(calc, "Delete") && !labelAllowed(calc, "7 "), "exact")
    expect(!labelAllowed("com.apple.Terminal", "7"), "labels need an allowed app")
    expect(textAllowed(calc, "42") && textAllowed(calc, "0123456789.+-*/="), "digits and operators")
    expect(!textAllowed(calc, "42\n") && !textAllowed(calc, "42\r"), "no Return")
    expect(!textAllowed(calc, "4a") && !textAllowed(calc, "") && !textAllowed(calc, String(repeating: "1", count: 17)),
           "chars and length")
    expect(POLICIES.values.allSatisfy { $0.typeChars.allSatisfy { KEYS[$0] != nil } }, "every allowed char has a key")
    expect(CaptureTarget.mainDisplay.arguments("/a.png") == ["-x", "-m", "-t", "png", "/a.png"],
           "only main monitor")
    expect(CaptureTarget.window(42, 7).arguments("/a.png") == ["-x", "-o", "-t", "png", "-l", "42", "/a.png"],
           "window stays window-only")
    expect(!outAllowed("shots/a.png") && !outAllowed("/tmp/a.jpg") && !outAllowed("/tmp/../tmp/a.png"), "out rules")
    expect(!outAllowed("/nonexistent-folder-deskhand/a.png"), "out folder must exist")
    expect(normalizeDisplay("\u{200E}1,234\u{200F}") == "1234" && normalizeDisplay("\u{2212}7") == "-7", "normalize")
    expect(looksNumeric("42") && looksNumeric("\u{2212}3.5") && !looksNumeric("Clear") && !looksNumeric(""),
           "numeric")
    let png = Data([0x89, 0x50, 0x4E, 0x47, 0x0D, 0x0A, 0x1A, 0x0A, 0, 0, 0, 13, 0x49, 0x48, 0x44, 0x52,
                    0, 0, 0, 230, 0, 0, 1, 152])
    expect(pngSize(png).map { $0 == (230, 408) } ?? false, "png size")
    expect(pngSize(Data("GIF89a".utf8)) == nil, "not png")
    // forms (docs/forms.md)
    let safari = "com.apple.Safari", chrome = "com.google.Chrome"
    expect(isForms(safari) && isForms(chrome) && !isForms(calc) && !isForms("com.microsoft.edgemac"), "browsers")
    expect(!labelAllowed(safari, "Submit") && !textAllowed(chrome, "a"), "no press or type in a browser")
    expect(normalizeLabel("  Short   description: ") == "Short description" && normalizeLabel("Caller *") == "Caller"
           && normalizeLabel("Caller*:") == "Caller" && normalizeLabel("Name:*") == "Name"
           && normalizeLabel("a:b") == "a:b" && normalizeLabel("Case") == "Case", "label normalize")
    expect(labelOK("Short description") && !labelOK("") && !labelOK("  : ") && !labelOK("a\nb")
           && !labelOK("ab\u{202E}c") && !labelOK(String(repeating: "x", count: 121)) && labelOK(String(repeating: "x", count: 120)),
           "label rules")
    expect(formTextAllowed("Printer on 3rd floor is down", role: "AXTextField") && formTextAllowed("", role: "AXTextField"),
           "text ok")
    expect(!formTextAllowed("a\nb", role: "AXTextField") && formTextAllowed("a\nb", role: "AXTextArea")
           && !formTextAllowed("a\rb", role: "AXTextArea") && !formTextAllowed("a\tb", role: "AXTextArea"),
           "newline only in a text area")
    expect(!formTextAllowed("x", role: "AXSecureTextField") && !formTextAllowed("x", role: "AXButton")
           && formTextAllowed("x", role: "AXComboBox"), "roles")
    expect(formTextAllowed(String(repeating: "y", count: 2000), role: "AXTextArea")
           && !formTextAllowed(String(repeating: "y", count: 2001), role: "AXTextArea")
           && !formTextAllowed("pay\u{2066}x", role: "AXTextField"), "length and bidi")
    expect(hostOK("localhost") && hostOK("the-internet.herokuapp.com") && hostOK("::1") && !hostOK("")
           && !hostOK("a b") && !hostOK("ex\u{00E4}mple.com"), "host")
    expect(normalizeReadBack("a\r\nb\rc") == "a\nb\nc", "read-back normalize")
    let one = ["--fill", safari, "--host", "localhost", "--label", "Caller", "--role", "AXTextField", "--text", "Ann"]
    expect(parseFill(one).map { $0.0 == "localhost" && $0.1.count == 1 && $0.1[0].text == "Ann" } ?? false, "parse one")
    expect(parseFill(one + ["--label", "--text", "--role", "AXTextArea", "--text", "--label"])
           .map { $0.1.count == 2 && $0.1[1].label == "--text" && $0.1[1].text == "--label" } ?? false, "positional")
    expect(parseFill(Array(one.dropLast())) == nil && parseFill(one + ["--label", "Caller:", "--role", "AXTextField",
           "--text", "B"]) == nil, "arity and one entry per label")
    expect(parseFill(["--fill", safari, "--host", "", "--label", "A", "--role", "AXTextField", "--text", "x"]) == nil
           && parseFill(["--fill", safari, "--host", "h", "--label", "A", "--role", "AXSecureTextField", "--text", "x"]) == nil
           && parseFill(["--fill", safari, "--host", "h", "--label", "A", "--role", "AXTextField", "--text", "x\ny"]) == nil
           && parseFill(["--fill", safari, "--host", "h"]) == nil
           && parseFill(["--fill", safari, "--host", "h", "--label", "A", "--rolx", "AXTextField", "--text", "x"]) == nil,
           "parse refusals")
    var many = ["--fill", safari, "--host", "h"]
    for i in 0..<21 { many += ["--label", "F\(i)", "--role", "AXTextField", "--text", "v"] }
    expect(parseFill(Array(many.prefix(4 + 20 * 6))) != nil && parseFill(many) == nil, "at most 20 fields")
    emit(.ok, ["selftest": "ok", "checks": checks])
}

// MARK: fixed native agenda
// BEGIN viewer supervision
enum OpenFailure: String {
    case foreground, idle, existing, seal, marker, spawn, dead, signature, challenge
    case missing, extra, path, bundle, pid, relaunch, exit, live
    case initialActive, initialMissing, initialDifferent
    case recheckActive, recheckMissing, recheckDifferent
    case windowActive, windowMissing, windowDifferent
    case trust, timeout, windows, count, owner, changed, subrole, identifier, minimized
    case tabsPresent, tabsEmpty, tabsError, documentPresent, documentEmpty, documentError
}

final class OpenTrace {
    struct Reason: CustomStringConvertible {
        let rawValue: String
        var description: String { rawValue }
    }
    private(set) var first: Reason?
    // First refused node check or subrole, as site or site:value. Fixed words,
    // AX names and AX status only, never text from the window.
    private(set) var detail: String?

    func note(_ passed: Bool, _ value: @autoclosure () -> String) -> Bool {
        if !passed && first == nil && detail == nil { detail = value() }
        return passed
    }

    func refuse(_ site: TurnSite?, _ cause: TurnCause) -> Bool {
        if first == nil, let site = site {
            first = Reason(rawValue: site.rawValue + cause.rawValue)
        }
        return false
    }

    func check(_ passed: Bool, _ failure: OpenFailure) -> Bool {
        if !passed && first == nil { first = Reason(rawValue: failure.rawValue) }
        return passed
    }
}

enum FrontSite {
    case initial, recheck, window

    func check(_ report: OpenTrace, _ active: Bool, _ same: Bool?) -> Bool {
        let failures: (OpenFailure, OpenFailure, OpenFailure)
        switch self {
        case .initial: failures = (.initialActive, .initialMissing, .initialDifferent)
        case .recheck: failures = (.recheckActive, .recheckMissing, .recheckDifferent)
        case .window: failures = (.windowActive, .windowMissing, .windowDifferent)
        }
        return report.check(!active, failures.0) && report.check(same != nil, failures.1) &&
            report.check(same == true, failures.2)
    }
}

enum TurnSite: String, CaseIterable {
    case preReserve, preSpawn, settle, firstWindow, confirmWindow
}

enum TurnCause: String {
    case nested = "Nested", stopped = "Stopped", count = "Count", budget = "Budget"
    case nonMain = "NonMain", finished = "Finished", cfStopped = "CFStopped"
    case handled = "Handled", unknown = "Unknown"
    case preQuiet = "PreQuiet", pump = "Pump", postQuiet = "PostQuiet"
    case clock = "Clock", trace = "Trace"
    case combined = "Combined", cumulative = "Cumulative"
}

// CF activity boundaries, not callback identities. No logging or allocation
// from the observer; 0 and 7 bound the measured call.
final class PumpPhases {
    private var observer: CFRunLoopObserver?
    private var recording = false
    private var last: UInt64 = 0
    private var phase = 0
    private var counts = [Int](repeating: 0, count: 6)
    private(set) var gap: UInt64 = 0, wait: UInt64 = 0
    private(set) var left = 0, right = 7
    private(set) var nested = false
    private(set) var invalid = false

    func install() -> Bool {
        _ = clock_gettime_nsec_np(CLOCK_THREAD_CPUTIME_ID)
        guard Thread.isMainThread, observer == nil,
              let o = CFRunLoopObserverCreateWithHandler(nil, CFRunLoopActivity.allActivities.rawValue,
                  true, 0, { [weak self] _, a in
                      self?.mark(a, DispatchTime.now().uptimeNanoseconds)
                  }) else { return false }
        observer = o
        CFRunLoopAddObserver(CFRunLoopGetMain(), o, .defaultMode)
        return CFRunLoopContainsObserver(CFRunLoopGetMain(), o, .defaultMode)
    }

    func remove() {
        if let o = observer { CFRunLoopObserverInvalidate(o) }
        observer = nil
    }

    private var spinning = false
    private var completed = 0
    private var openPass = false
    private var floor: UInt64 = 0

    // Keep last (the last activity boundary) across polls. The clock
    // floor also includes poll checks, without splitting the gap.
    func spin(_ ns: UInt64, now: () -> UInt64, stopped: () -> Bool) -> CFRunLoopRunResult? {
        spinning = true
        let start = now()
        guard observer != nil, start >= last else { invalid = true; return nil }
        floor = start
        for _ in 0..<1_000_000 {
            guard recording, !openPass, phase == (completed == 0 ? 0 : 6),
                  counts[0] == completed, counts[5] == completed else {
                nested = true; return nil
            }
            openPass = true
            let result = CFRunLoopRunInMode(.defaultMode, 0, false)
            guard openPass, phase == 6, counts[0] == completed + 1,
                  counts[5] == completed + 1 else {
                nested = true; return result
            }
            openPass = false
            completed += 1
            guard result == .timedOut, !nested, !invalid, !stopped() else { return result }
            let current = now()
            guard current >= floor, current >= last else { invalid = true; return nil }
            floor = current
            if current - start >= ns || nested || invalid || stopped() { return result }
        }
        invalid = true
        return nil
    }

    func begin(_ t: UInt64) {
        spinning = false; completed = 0; openPass = false
        for i in counts.indices { counts[i] = 0 }
        last = t; phase = 0; gap = 0; wait = 0
        left = 0; right = 7; nested = false; invalid = false
        recording = true
    }

    private func advance(_ next: Int, _ t: UInt64) {
        if spinning && t < floor { invalid = true }
        guard t >= last else { invalid = true; return }
        let delta = t - last
        if delta > gap { gap = delta; left = phase; right = next }
        if phase == 4 && next == 5 { wait += delta }
        if (phase == 4) != (next == 5) { nested = true }
        phase = next; last = t
    }

    func mark(_ a: CFRunLoopActivity, _ t: UInt64) {
        guard recording else { return }
        let next: Int
        switch a {
        case .entry: next = 1
        case .beforeTimers: next = 2
        case .beforeSources: next = 3
        case .beforeWaiting: next = 4
        case .afterWaiting: next = 5
        case .exit: next = 6
        default: invalid = true; return
        }
        if spinning {
            let expecting = counts[0] == completed
            if !openPass || counts[5] != completed || expecting != (next == 1)
                || (expecting && phase != (completed == 0 ? 0 : 6)) { nested = true }
        } else if (phase == 0) != (next == 1) || phase == 6 { nested = true }
        if counts[next-1] >= 1_000_000 { invalid = true; return }
        counts[next-1] += 1
        advance(next,t)
    }

    func end(_ t: UInt64) {
        recording = false
        if spinning {
            if observer == nil || openPass || completed == 0 || phase != 6
                || counts[0] != completed || counts[5] != completed { nested = true }
        } else if observer != nil && (phase != 6 || counts[0] != 1 || counts[5] != 1) { nested = true }
        advance(7,t)
    }

    func save(in row: inout [Any]) {
        for i in counts.indices { row[12+i] = counts[i] }
        row[18] = gap; row[19] = left; row[20] = right
        row[21] = wait; row[22] = nested ? 1 : 0
    }
}

enum LaterSite: Int { case refresh = 5, refreshed, reap }

// Only the private settle loop can keep measuring after a pump veto.
// Public entry and every action remain poisoned independently of OpenTrace.
final class ViewerTurns {
    private let now: () -> UInt64
    private let main: () -> Bool
    private let pump: ((UInt64) -> CFRunLoopRunResult?)?
    private var budget: UInt64 = 3_500_000_000
    private var active: (OpenTrace, TurnSite?)?
    private var stopped = false
    private var veto = false
    private var lastEnd: UInt64 = 0
    private let phases = PumpPhases()
    private var storage = (0..<240).map { _ in [Any](repeating: 0, count: 23) }
    private var count = 0
    var vectors: [[Any]] { Array(storage.prefix(count)) }
    private(set) var terminal = "ok"

    init(now: @escaping () -> UInt64 = { DispatchTime.now().uptimeNanoseconds },
         main: @escaping () -> Bool = { Thread.isMainThread },
         pump: ((UInt64) -> CFRunLoopRunResult?)? = nil) {
        self.now = now; self.main = main; self.pump = pump
    }

    func install() {
        if !phases.install() { stopped = true; terminal = "Trace" }
    }

    func finish() -> [Any] {
        phases.remove()
        return [terminal, vectors]
    }

    func allowEntry(_ report: OpenTrace, site: TurnSite? = nil) -> Bool {
        if let (outer, origin) = active {
            stopped = true
            terminal = "Nested"
            return outer.refuse(origin, .nested)
        }
        return (!stopped && !veto) || report.refuse(site, .stopped)
    }

    func turn(_ report: OpenTrace, _ quiet: () -> Bool, site: TurnSite? = nil,
              ns: UInt64 = 2_000_000, later: LaterSite = .refresh) -> Bool {
        allowEntry(report, site: site) && measure(report, quiet, site, ns, later, settling: false)
    }

    private func measure(_ report: OpenTrace, _ quiet: () -> Bool, _ site: TurnSite?,
                         _ ns: UInt64, _ later: LaterSite, settling: Bool) -> Bool {
        func stop(_ cause: TurnCause) -> Bool {
            stopped = true
            terminal = cause.rawValue
            return report.refuse(site, cause)
        }
        guard count < 240 else { return stop(.count) }
        guard budget >= ns else { return stop(.budget) }
        active = (report, site)
        defer { active = nil }
        let start = now()
        guard start >= lastEnd else { return stop(.clock) }
        guard report.check(quiet(), .idle), !stopped else {
            if !stopped { stopped = true; terminal = "idle" }
            return false
        }
        guard main() else { return stop(.nonMain) }
        let before = now()
        guard before >= start else { return stop(.clock) }
        phases.begin(before)
        let cpuStart = clock_gettime_nsec_np(CLOCK_THREAD_CPUTIME_ID)
        let result: CFRunLoopRunResult?
        if let fake = pump {
            result = fake(ns)
        } else if settling {
            result = phases.spin(ns, now: now, stopped: { self.stopped })
        } else {
            result = CFRunLoopRunInMode(.defaultMode, Double(ns) / 1e9, false)
        }
        let cpuEnd = clock_gettime_nsec_np(CLOCK_THREAD_CPUTIME_ID)
        let after = now()
        phases.end(after)
        let cpu: Any = cpuEnd >= cpuStart && cpuStart > 0 ? (cpuEnd - cpuStart) as Any : -1
        var post = false
        var end = after
        var bits = 0
        var outcome = "ok"
        defer {
            if !post && after >= before {
                let elapsed = after - start
                if before - start > 80_000_000 { bits |= 1 }
                if after - before > 80_000_000 { bits |= 2 }
                if elapsed > 80_000_000 && bits == 0 { bits |= 8 }
                if elapsed > budget { bits |= 16 }
                budget -= min(elapsed, budget)
            }
            let lane = site.flatMap { TurnSite.allCases.firstIndex(of: $0) } ?? later.rawValue
            let stamp: Any = post ? end as Any : -1
            storage[count][0] = count
            storage[count][1] = lane
            storage[count][2] = ns
            storage[count][3] = start
            storage[count][4] = before
            storage[count][5] = after
            storage[count][6] = stamp
            storage[count][7] = result?.rawValue ?? 0
            storage[count][8] = stopped ? terminal : outcome
            storage[count][9] = budget
            storage[count][10] = bits
            storage[count][11] = cpu
            phases.save(in: &storage[count])
            count += 1
        }
        guard !stopped else { return false }
        guard after >= before else { return stop(.clock) }
        switch result {
        case .timedOut: break
        case .finished: return stop(.finished)
        case .stopped: return stop(.cfStopped)
        case .handledSource: return stop(.handled)
        default: return stop(.unknown)
        }
        let idle = report.check(quiet(), .idle)
        end = now()
        post = true
        guard end >= after else { return stop(.clock) }
        lastEnd = end
        let elapsed = end - start
        let cap: UInt64 = 80_000_000
        if before - start > cap { bits |= 1 }
        if after - before > cap { bits |= 2 }
        if end - after > cap { bits |= 4 }
        if elapsed > cap && bits == 0 { bits |= 8 }
        if elapsed > budget { bits |= 16 }
        budget -= min(elapsed, budget)
        guard !stopped else { return false }
        guard idle else { stopped = true; terminal = "idle"; return false }
        if bits & 1 != 0 { return stop(.preQuiet) }
        if bits & 2 != 0 {
            if !settling { return stop(.pump) }
            veto = true
            _ = report.refuse(site, .pump)
            outcome = "Pump"
        }
        if bits & 4 != 0 { return stop(.postQuiet) }
        if bits & 8 != 0 { return stop(.combined) }
        if bits & 16 != 0 { return stop(.cumulative) }
        if phases.invalid || phases.nested { return stop(.trace) }
        return true
    }

    // alive is sampled between turns, outside their measured intervals.
    func settle(_ report: OpenTrace, _ quiet: () -> Bool, alive: () -> Bool = { true }) -> Bool {
        guard allowEntry(report, site: .settle) else { return false }
        let start = now()
        repeat {
            guard measure(report, quiet, .settle, 10_000_000, .refresh, settling: true) else { return false }
            guard report.check(alive(), .dead) else { stopped = true; terminal = "dead"; return false }
            let t = now()
            guard t >= lastEnd && t >= start else {
                stopped = true; terminal = "Clock"
                return report.refuse(.settle, .clock)
            }
            if t - start >= 2_000_000_000 { break }
        } while true
        if veto { stopped = true; terminal = "window"; return false }
        return true
    }
}

func launchViewer(report: OpenTrace, quiet: () -> Bool, absent: () -> Bool, reserve: () -> Bool,
                  sealed: () -> Bool, spawn: () -> Bool, live: () -> Bool,
                  signed: () -> Bool, send: () -> Bool) -> Bool {
    let ok = report.check
    return ok(quiet(), .idle) && ok(absent(), .existing) && ok(sealed(), .seal) &&
        ok(reserve(), .marker) && ok(absent(), .existing) && ok(quiet(), .idle) &&
        ok(spawn(), .spawn) && ok(live(), .dead) && ok(sealed(), .seal) &&
        ok(signed(), .signature) && ok(live(), .dead) && ok(quiet(), .idle) && ok(send(), .challenge)
}

func viewerBound(report: OpenTrace, count: Int, path: Bool, bundle: Bool, pid: Bool, same: Bool,
                 running: Bool, front: @autoclosure () -> Bool, live: () -> Bool, signed: () -> Bool,
                 quiet: () -> Bool, reserved: () -> Bool) -> Bool {
    let ok = report.check
    return ok(count == 1, .extra) && ok(path, .path) && ok(bundle, .bundle) &&
        ok(pid, .pid) && ok(same, .relaunch) && ok(running, .exit) && front() &&
        ok(reserved(), .marker) && ok(live(), .live) && ok(signed(), .signature) &&
        ok(live(), .live) && ok(quiet(), .idle)
}

func viewerClosed(_ status: Int32?, _ bytes: Data, _ token: String, absent: Bool, quiet: Bool) -> Bool {
    status == 0 && bytes == Data(("pass18:" + token).utf8) && absent && quiet
}

// Exact wait result only. The viewer's exit codes are listed in docs/deskhand.md.
func childFate(_ reaped: Bool, _ status: Int32) -> String {
    let low = status & 0x7f
    guard reaped, low != 0x7f else { return "unknown" }
    return low == 0 ? "exit:\((status >> 8) & 0xff)" : "signal:\(low)"
}

private let parentID = "local.synthetics.deskhand4"
private let viewerID = parentID + ".viewer"
private let parentPath = "/Users/david/projects/synthetics/.synthetics/management/screen-guard/deskhand/Deskhand.app"
private let viewerPath = parentPath + "/Contents/Helpers/AgendaViewer.app"
private let viewerBin = viewerPath + "/Contents/MacOS/AgendaViewer"
private let viewerMarker = "/private/tmp/deskhand-viewer-r1"

private func parentVerified() -> Bool {
    guard let outer = verifiedHash(parentPath, parentID, 0) else { return false }
    return verifiedHash(parentPath + "/Contents/MacOS/Deskhand", parentID, getpid()) == outer
}

private func verifiedHash(_ path: String, _ id: String, _ pid: pid_t, team: String = "99DTFK53X4") -> Data? {
    let rule = "anchor apple generic and identifier \"\(id)\" and certificate leaf[subject.OU] = \"\(team)\" and certificate leaf[field.1.2.840.113635.100.6.1.13] exists and certificate 1[field.1.2.840.113635.100.6.2.6] exists"
    var req: SecRequirement?
    var code: SecStaticCode?
    let url = URL(fileURLWithPath: path)
    guard url.resolvingSymlinksInPath().path == path,
          SecRequirementCreateWithString(rule as CFString, [], &req) == errSecSuccess,
          let req else { return nil }
    if pid == 0 {
        guard SecStaticCodeCreateWithPath(url as CFURL, [], &code) == errSecSuccess,
              let disk = code,
              SecStaticCodeCheckValidity(disk, SecCSFlags(rawValue: kSecCSStrictValidate | kSecCSCheckAllArchitectures), req) == errSecSuccess
        else { return nil }
    } else {
        var name = [CChar](repeating: 0, count: 4096)
        var guest: SecCode?
        guard pid > 1, proc_pidpath(pid, &name, 4096) > 0, String(cString: name) == path,
              SecCodeCopyGuestWithAttributes(nil, [kSecGuestAttributePid: pid] as CFDictionary, [], &guest) == errSecSuccess,
              let guest, SecCodeCheckValidity(guest, [], req) == errSecSuccess,
              SecCodeCopyStaticCode(guest, [], &code) == errSecSuccess else { return nil }
    }
    var info: CFDictionary?
    guard let code, SecCodeCopySigningInformation(code, [], &info) == errSecSuccess,
          let hash = (info as NSDictionary?)?[kSecCodeInfoUnique] as? Data, !hash.isEmpty else { return nil }
    return hash
}

// Own the only waitpid. Never infer continuity from a PID after reap.
// BEGIN spawn record
struct SpawnIdentity: Encodable, Equatable {
    var pid: Int32
    var sec, usec: UInt64
    var executable: String
    var dev: dev_t
    var ino: ino_t
    let lstartUTC: String

    init(pid: Int32, sec: UInt64, usec: UInt64, executable: String, dev: dev_t, ino: ino_t) {
        self.pid = pid
        self.sec = sec
        self.usec = usec
        self.executable = executable
        self.dev = dev
        self.ino = ino
        let f = DateFormatter()
        f.locale = Locale(identifier: "en_US_POSIX")
        f.timeZone = TimeZone(secondsFromGMT: 0)
        f.dateFormat = "yyyy-MM-dd'T'HH:mm:ss"
        lstartUTC = f.string(from: Date(timeIntervalSince1970: Double(sec))) +
            String(format: ".%06lluZ", usec)
    }
}

// One exclusive append, never reopen for writing. Keep the descriptor to
// detect replacement, compare exact bytes (including newline), not parsed JSON.
final class SpawnRecord {
    private let dir: String
    private var path: String { dir + "/viewer-spawn.jsonl" }
    private var fd: Int32 = -1
    private var bytes = Data()
    private(set) var original: SpawnIdentity?

    init(_ dir: String) { self.dir = dir }
    deinit { if fd >= 0 { close(fd) } }

    func prepare() -> Bool {
        var s = stat()
        guard fd < 0, dir.range(of: #"/jobs/job-[0-9a-f]{32}\z"#, options: .regularExpression) != nil,
              let canonical = realpath(dir, nil) else { return false }
        defer { free(canonical) }
        guard String(cString: canonical) == dir, lstat(dir, &s) == 0,
              s.st_mode == S_IFDIR | 0o700, s.st_uid == geteuid() else { return false }
        fd = open(path, O_RDWR | O_CLOEXEC | O_CREAT | O_EXCL | O_APPEND | O_NOFOLLOW, 0o600)
        return fd >= 0 && intact(0)
    }

    private func intact(_ n: Int) -> Bool {
        var a = stat(), b = stat()
        return fd >= 0 && fstat(fd, &a) == 0 && lstat(path, &b) == 0 &&
            a.st_ino == b.st_ino && a.st_dev == b.st_dev && a.st_uid == geteuid() &&
            a.st_mode == S_IFREG | 0o600 && a.st_nlink == 1 && a.st_size == n
    }

    func append(_ value: SpawnIdentity) -> Bool {
        guard original == nil, intact(0), var line = try? JSONEncoder().encode(value) else { return false }
        line.append(10)
        let written = line.withUnsafeBytes { Darwin.write(fd, $0.baseAddress, $0.count) }
        guard written == line.count, fsync(fd) == 0 else { return false }
        bytes = line
        original = value
        return matches(value)
    }

    func matches(_ value: SpawnIdentity) -> Bool {
        guard original == value, intact(bytes.count) else { return false }
        var copy = Data(count: bytes.count + 1)
        let n = copy.withUnsafeMutableBytes { pread(fd, $0.baseAddress, $0.count, 0) }
        return n == bytes.count && copy.prefix(n) == bytes && intact(n)
    }
}
// END spawn record

// Main-thread sampling plus a sticky notification latch. NSRunningApplication
// equality binds a running instance, not a reusable PID. Never inspect the
// external app's AX tree or serialize its identity. Notifications and samples
// cannot rule out an unobserved transient.
private final class ExternalFront {
    private final class Latch: @unchecked Sendable {
        private let lock = NSLock()
        private var changed = false
        func fail() {
            lock.lock(); defer { lock.unlock() }
            changed = true
        }
        var intact: Bool {
            lock.lock(); defer { lock.unlock() }
            return !changed
        }
    }

    private let latch = Latch()
    private var observers = [NSObjectProtocol]()
    private let baseline: NSRunningApplication?

    init() {
        let center = NSWorkspace.shared.notificationCenter
        let flag = latch
        for name in [NSWorkspace.didActivateApplicationNotification,
                     NSWorkspace.didDeactivateApplicationNotification] {
            observers.append(center.addObserver(forName: name, object: nil, queue: nil) { _ in
                flag.fail()
            })
        }
        baseline = NSWorkspace.shared.frontmostApplication
    }

    deinit {
        for token in observers { NSWorkspace.shared.notificationCenter.removeObserver(token) }
    }

    func same() -> Bool? {
        guard let first = baseline, let app = NSWorkspace.shared.frontmostApplication,
              let id = app.bundleIdentifier, !id.isEmpty else {
            latch.fail()
            return nil
        }
        guard app == first, !app.isTerminated, app.isActive,
              app.processIdentifier > 1, app.processIdentifier != getpid(),
              id != parentID, id != viewerID else {
            latch.fail()
            return false
        }
        return latch.intact
    }
}

private final class ViewerChild {
    let front = ExternalFront()
    private let record: SpawnRecord
    let report = OpenTrace()
    let turns = ViewerTurns()
    let token = UUID().uuidString
    let expected: String
    private var marker = stat()
    private var hash: Data?
    private var pid: pid_t = -1
    private var lifetime: Int32 = -1 // sole writer; held until helper exits
    private var input: Int32 = -1
    private var output: Int32 = -1
    var launched: Bool { pid > 1 }
    init(_ digest: String, _ job: String) { expected = digest; record = SpawnRecord(job) }

    func apps() -> [NSRunningApplication] {
        NSRunningApplication.runningApplications(withBundleIdentifier: viewerID)
    }

    func reserved() -> Bool {
        var s = stat()
        return lstat(viewerMarker, &s) == 0 && s.st_mode == S_IFDIR | 0o700 &&
            s.st_uid == geteuid() && s.st_dev == marker.st_dev && s.st_ino == marker.st_ino
    }

    private func sealed() -> Bool {
        guard parentVerified(),
              let nested = verifiedHash(viewerPath, viewerID, 0),
              hash == nil || hash == nested,
              let data = try? Data(contentsOf: URL(fileURLWithPath: viewerBin)),
              SHA256.hash(data: data).map({ String(format: "%02x", $0) }).joined() == expected
        else { return false }
        hash = nested
        return true
    }

    private var ended = false
    private(set) var fate = "none"
    func live() -> Bool {
        var status: Int32 = 0
        guard launched, !ended else { return false }
        let done = waitpid(pid, &status, WNOHANG)
        if done == 0 { fate = "running"; return true }
        ended = true
        fate = childFate(done == pid, status)
        return false
    }

    // After a stop only: a viewer refusing on its own may still be exiting.
    // Observe for about 200 ms by the clock, as sleeps can overrun when throttled.
    // Never signal it.
    func lastFate() -> String {
        let start = DispatchTime.now().uptimeNanoseconds
        while live(), DispatchTime.now().uptimeNanoseconds - start < 200_000_000 {
            timedSleep(20_000)
        }
        return fate
    }

    private func signed() -> Bool {
        guard let hash else { return false }
        return verifiedHash(viewerBin, viewerID, pid) == hash
    }

    private func identity() -> SpawnIdentity? {
        var info = proc_bsdinfo()
        var name = [CChar](repeating: 0, count: 4096)
        let size = Int32(MemoryLayout.size(ofValue: info))
        guard launched, !ended, reserved(),
              proc_pidinfo(pid, PROC_PIDTBSDINFO, 0, &info, size) == size,
              info.pbi_pid == UInt32(pid), info.pbi_ppid == UInt32(getpid()),
              info.pbi_start_tvsec > 0, info.pbi_start_tvusec < 1_000_000,
              proc_pidpath(pid, &name, 4096) > 0, String(cString: name) == viewerBin
        else { return nil }
        return SpawnIdentity(pid: pid, sec: info.pbi_start_tvsec, usec: info.pbi_start_tvusec,
                             executable: viewerBin, dev: marker.st_dev, ino: marker.st_ino)
    }

    private func recordedSpawn() -> Bool {
        let ready = spawn()
        // Even if pipe teardown failed, try to record before any waitpid.
        guard let sample = identity(), record.append(sample) else { return false }
        return ready
    }

    // One-shot helper exits on every failure, releasing all pipe ends.
    private func spawn() -> Bool {
        var challenge = [Int32](repeating: -1, count: 2)
        var callback = challenge
        var lease = challenge
        var files: posix_spawn_file_actions_t?
        var options: posix_spawnattr_t?
        guard pipe(&challenge) == 0, pipe(&callback) == 0,
              pipe(&lease) == 0, fcntl(lease[0], F_SETFL, O_NONBLOCK) == 0,
              (challenge + callback + lease).allSatisfy({ $0 > 2 }),
              fcntl(challenge[1], F_SETNOSIGPIPE, 1) == 0,
              fcntl(callback[0], F_SETFL, O_NONBLOCK) == 0,
              posix_spawn_file_actions_init(&files) == 0, posix_spawnattr_init(&options) == 0,
              posix_spawnattr_setflags(&options, Int16(POSIX_SPAWN_CLOEXEC_DEFAULT)) == 0,
              posix_spawn_file_actions_adddup2(&files, challenge[0], 0) == 0,
              posix_spawn_file_actions_adddup2(&files, callback[1], 1) == 0,
              // fd 3 may be challenge[0]; copy stdin and stdout first.
              posix_spawn_file_actions_adddup2(&files, lease[0], 3) == 0,
              posix_spawn_file_actions_addopen(&files, 2, "/dev/null", O_WRONLY, 0) == 0,
              let path = strdup(viewerBin) else { return false }
        defer {
            free(path)
            posix_spawn_file_actions_destroy(&files)
            posix_spawnattr_destroy(&options)
        }
        var argv: [UnsafeMutablePointer<CChar>?] = [path, nil]
        var env: [UnsafeMutablePointer<CChar>?] = [nil]
        var child: pid_t = -1
        guard posix_spawn(&child, viewerBin, &files, &options, &argv, &env) == 0 else { return false }
        pid = child
        input = challenge[1]
        output = callback[0]
        lifetime = lease[1]
        return close(challenge[0]) == 0 && close(callback[1]) == 0 && close(lease[0]) == 0
    }

    func launch(_ quiet: () -> Bool) -> Bool {
        var held = false
        return launchViewer(report: report, quiet: quiet, absent: {
            guard self.turns.turn(self.report, quiet, site: held ? .preSpawn : .preReserve), self.apps().isEmpty else { return false }
            return !held || (self.report.check(self.reserved(), .marker) && self.report.check(self.sealed(), .seal))
        }, reserve: {
            held = true
            return self.record.prepare() && mkdir(viewerMarker, 0o700) == 0 && lstat(viewerMarker, &self.marker) == 0 && self.reserved()
        }, sealed: sealed, spawn: recordedSpawn, live: live, signed: signed, send: {
            self.reserved() && Darwin.write(self.input, self.token, 36) == 36 && close(self.input) == 0
        })
    }

    func current(_ owner: NSRunningApplication?, _ quiet: () -> Bool) -> NSRunningApplication? {
        guard report.check(live(), .dead) else { return nil }
        let list = apps()
        guard report.check(!list.isEmpty, .missing), let app = list.first,
              viewerBound(report: report, count: list.count, path: app.executableURL?.path == viewerBin,
              bundle: app.bundleURL?.path == viewerPath && app.bundleIdentifier == viewerID,
              pid: app.processIdentifier == pid, same: owner == nil || owner == app,
              running: !app.isTerminated, front: (owner == nil ? FrontSite.initial : .recheck).check(
                  report, app.isActive, front.same()),
              live: live, signed: signed, quiet: quiet, reserved: reserved) else { return nil }
        return app
    }

    func pending() -> Bool {
        var byte: UInt8 = 0
        guard let sample = identity(), record.matches(sample) else { return false }
        return read(output, &byte, 1) == -1 && errno == EAGAIN
    }

    func confirm(_ quiet: () -> Bool) -> Bool {
        guard launched, !ended, let sample = record.original else { return false }
        var status: Int32 = 0
        for _ in 0..<40 {
            guard quiet(), reserved(), record.matches(sample) else { return false }
            let done = waitpid(pid, &status, WNOHANG)
            if done == 0 { timedSleep(50_000); continue }
            ended = true
            fate = childFate(done == pid, status)
            var bytes = [UInt8](repeating: 0, count: 44)
            guard done == pid, read(output, &bytes, 44) == 43,
                  read(output, &bytes[43], 1) == 0,
                  turns.turn(report, quiet, later: .reap), reserved(), record.matches(sample) else { return false }
            return viewerClosed(status, Data(bytes.prefix(43)), token, absent: apps().isEmpty, quiet: quiet())
        }
        return false
    }
}
// END viewer supervision


// BEGIN agenda policy
struct AgendaFrame<Node: Equatable> {
    var window: Node
    var pages = [String]()
    var fields = [Node]()
    var eligible = false
    var value: String?
    var rows = [String]()
    var lists = 0
    var namedResults = false

    var slot: Bool {
        pages.sorted() == ["Cedar 14:30 UTC ROOM7", "Maple 16:00 UTC ROOM9"]
    }
}

struct AgendaReceipt {
    var stage = "open"
    var slot = false
    var setter = "untouched"
    var result = false
    var closed = false
}

func agendaTrial<Node: Equatable>(start: () -> Bool, observe: () -> AgendaFrame<Node>?,
    quiet: () -> Bool, write: (Node) -> Bool, close: (Node) -> Bool, pause: () -> Void) -> AgendaReceipt {
    var r = AgendaReceipt()
    guard quiet(), start(), quiet() else { return r }
    r.stage = "document"
    guard let a = observe(), a.slot, quiet() else { return r }
    r.slot = true
    r.stage = "field"
    func stable(_ b: AgendaFrame<Node>) -> Bool {
        b.window == a.window && b.fields == a.fields && b.eligible && b.slot
    }
    func empty(_ b: AgendaFrame<Node>) -> Bool {
        stable(b) && b.value == "" && b.rows.isEmpty && b.lists == 0
    }
    guard a.fields.count == 1, empty(a), let b = observe(), empty(b), quiet() else { return r }
    r.stage = "write"
    r.setter = "uncertain"
    guard write(a.fields[0]), quiet() else { return r }
    r.stage = "readback"
    for _ in 0..<6 {
        pause()
        guard quiet(), let c = observe(), stable(c), c.value == "Cedar", quiet() else { return r }
        r.setter = "verified"
        r.stage = "results"
        if c.rows.isEmpty { continue }
        guard c.lists == 1, c.namedResults, c.rows == ["Cedar 14:30 UTC ROOM7"] else { return r }
        r.result = true
        r.stage = "close"
        guard quiet(), close(a.window), quiet() else { return r }
        r.closed = true
        r.stage = "complete"
        break
    }
    return r
}
// END agenda policy

private func agendaNodes(_ node: AXUIElement, _ key: String) -> [AXUIElement]? {
    guard let list = attr(node, key) as? [AnyObject], list.count <= 256,
          list.allSatisfy({ CFGetTypeID($0) == AXUIElementGetTypeID() }) else { return nil }
    return list as? [AXUIElement]
}

private func agendaFlag(_ node: AXUIElement, _ key: String, _ expected: Bool = true) -> Bool {
    guard let v = attr(node, key), CFGetTypeID(v) == CFBooleanGetTypeID() else { return false }
    return (v as? Bool) == expected
}

private func agendaPID(_ node: AXUIElement, _ pid: pid_t) -> Bool {
    var actual: pid_t = -1
    return AXUIElementGetPid(node, &actual) == .success && actual == pid
}

private final class AgendaSession {
    let child: ViewerChild
    init(_ expected: String, _ job: String) { child = ViewerChild(expected, job) }
    var owner: NSRunningApplication?
    var root: AXUIElement?
    var original: AXUIElement?
    var directNodes = [AXUIElement]()
    var originalClose: AXUIElement?
    var written: AXUIElement?

    func quiet() -> Bool {
        child.report.check(child.front.same() == true, .foreground) &&
            child.report.check(ticks() - nativeStart < 15_000_000_000 && valueQuiet(), .idle)
    }

    func start() -> Bool {
        guard child.report.check(AXIsProcessTrusted(), .trust), child.launch(quiet) else { return false }
        guard child.turns.settle(child.report, quiet, alive: child.live),
              let app = child.current(nil, quiet) else { return false }
        owner = app
        root = AXUIElementCreateApplication(app.processIdentifier)
        guard child.report.check(AXUIElementSetMessagingTimeout(root!, 0.4) == .success, .timeout),
              child.turns.turn(child.report, quiet, site: .firstWindow), let w = window() else { return false }
        original = w
        return child.turns.turn(child.report, quiet, site: .confirmWindow) && window() == w
    }

    // The second turn invalidates even the first identity/foreground sample.
    // window() and the entire ensuing frame/commit pass never pump.
    func refresh() -> Bool {
        child.turns.turn(child.report, quiet) && window() != nil &&
            child.turns.turn(child.report, quiet, later: .refreshed)
    }

    func window() -> AXUIElement? {
        let ok = child.report.check, note = child.report.note
        guard let app = owner, child.current(app, quiet) == app, let ax = root else { return nil }
        let list = agendaNodes(ax, "AXWindows")
        guard ok(note(list != nil, "windows:" + reading(ax, "AXWindows")), .windows), let windows = list, ok(windows.count == 1, .count),
              let w = windows.first, ok(note(agendaPID(w, app.processIdentifier), "windowOwner:" + ownerReading(w)), .owner),
              ok(original == nil || original == w, .changed),
              // AppKit reports a titled window that cannot become main as a dialog.
              ok(note(str(w, "AXSubrole") == "AXDialog", "window:" + subrole(w)), .subrole),
              isolated(w, window: true),
              ok(note(str(w, "AXIdentifier") == child.token, "identifier:" + reading(w, "AXIdentifier")), .identifier),
              ok(note(agendaFlag(w, "AXMinimized", false), "minimized:" + reading(w, "AXMinimized")), .minimized),
              FrontSite.window.check(child.report, app.isActive,
                  child.front.same()),
              quiet() else { return nil }
        return w
    }

    func statusName(_ status: AXError) -> String {
        switch status {
        case .success: return "success"
        case .attributeUnsupported: return "unsupported"
        case .noValue: return "noValue"
        default: return "error\(status.rawValue)"
        }
    }

    // Why a refused read was refused: its status, or other for a wrong value.
    func reading(_ el: AXUIElement, _ key: String) -> String {
        let status = fixtureRead(el, key).0
        return status == .success ? "other" : statusName(status)
    }

    func ownerReading(_ el: AXUIElement) -> String {
        var pid: pid_t = -1
        let status = AXUIElementGetPid(el, &pid)
        return status == .success ? "other" : statusName(status)
    }

    // Fixed AppKit names only. Anything else is other, never the raw string.
    func subrole(_ el: AXUIElement) -> String {
        let (status, raw) = fixtureRead(el, "AXSubrole")
        guard status == .success else { return statusName(status) }
        let known = ["AXStandardWindow", "AXDialog", "AXSystemDialog", "AXFloatingWindow",
                     "AXSystemFloatingWindow", "AXUnknown", "AXTabButton", "AXSearchField"]
        return known.first { $0 == raw as? String } ?? "other"
    }

    // Unsupported optional metadata is normal. Unknown/error is not absence.
    // Every AppKit window has AXDocument; noValue there means no document.
    func isolated(_ el: AXUIElement, window: Bool = false) -> Bool {
        let (tabs, _) = fixtureRead(el, "AXTabs")
        guard child.report.check(tabs == .attributeUnsupported,
            tabs == .success ? .tabsPresent : tabs == .noValue ? .tabsEmpty : .tabsError)
        else { return false }
        let (sub, raw) = fixtureRead(el, "AXSubrole")
        if sub != .attributeUnsupported {
            guard sub == .success, let name = raw as? String,
                  !name.hasPrefix("AXTab") else {
                _ = child.report.note(false, "node:" + subrole(el))
                return child.report.check(false, .subrole)
            }
        }
        let doc = fixtureRead(el, "AXDocument").0
        return child.report.check(doc == .attributeUnsupported || (window && doc == .noValue),
            doc == .success ? .documentPresent : doc == .noValue ? .documentEmpty : .documentError)
    }

    func bound(_ el: AXUIElement, to w: AXUIElement) -> Bool {
        guard let parent = attr(el, "AXWindow") else { return false }
        return CFEqual(parent, w)
    }

    func observe() -> AgendaFrame<AXUIElement>? {
        guard refresh(), let w = window(), let app = owner else { return nil }
        let note = child.report.note
        var frame = AgendaFrame(window: w)
        var nodes = [(AXUIElement, String, String, AXUIElement)]()
        var button: AXUIElement?
        var seen = Set<String>()
        var visited = [AXUIElement]()
        // Only the fixed two-level viewer layout. Complete all structural
        // checks (including later siblings) before requesting any AXValue.
        func named(_ el: AXUIElement) -> String? {
            let role = str(el, "AXRole")
            return note(role != nil, "role") ? role : nil
        }
        func visit(_ el: AXUIElement, parent: String, direct: AXUIElement) -> Bool {
            guard note(visited.count < 32 && !visited.contains(el), "repeated"), quiet(),
                  note(agendaPID(el, app.processIdentifier), "nodeOwner"),
                  let role = named(el), isolated(el, window: parent.isEmpty),
                  note(parent.isEmpty || bound(el, to: w), "bound"),
                  note(parent.isEmpty || directChild(el, direct), "parent") else { return false }
            visited.append(el)
            var branch = "leaf"
            switch (parent, role) {
            case ("", "AXWindow"): branch = "window"
            case ("query", "AXButton"): break
            case ("window", "AXButton"):
                guard note(button == nil && closeControl(el, w), "closeControl") else { return false }
                button = el
            case ("window", "AXStaticText") where attr(w, "AXTitleUIElement").map({ CFEqual($0, el) }) == true:
                break
            default:
                guard let id = str(el, "AXIdentifier"), seen.insert(id).inserted else { return note(false, "nodeIdentifier") }
                switch (parent, role, id) {
                case ("window", "AXTextField", "query"):
                    guard note(str(el, "AXSubrole") == "AXSearchField", "query:" + subrole(el)) else { return false }
                    branch = id
                case ("window", "AXGroup", "results"): branch = id
                case ("window", "AXStaticText", "body-0"), ("window", "AXStaticText", "body-1"),
                     ("results", "AXStaticText", "heading"), ("results", "AXStaticText", "hit-0"): break
                default: return note(false, "layout")
                }
                nodes.append((el, role, id, direct))
            }
            let (status, raw) = fixtureRead(el, kAXChildrenAttribute)
            if status == .attributeUnsupported && ["leaf","query"].contains(branch) { return true }
            // NSButton has AXChildren without a value. Only a leaf may.
            if status == .noValue && branch == "leaf" { return true }
            guard note(status == .success, "children:" + statusName(status)),
                  let kids = raw as? [AXUIElement], note(kids.count <= 16, "childCount") else { return false }
            if el == w { directNodes = kids }
            return kids.allSatisfy { visit($0, parent: branch, direct: el) }
        }
        guard visit(w, parent: "", direct: w), note(button != nil, "noClose"), let close = button,
              note(originalClose == nil || originalClose == close, "closeChanged"), window() == w else { return nil }
        originalClose = close
        for (el, role, id, direct) in nodes {
            guard quiet(), note(agendaPID(el, app.processIdentifier) && bound(el, to: w) && directChild(el, direct), "nodeChanged"),
                  isolated(el),
                  note(str(el, "AXRole") == role && str(el, "AXIdentifier") == id, "nodeChanged") else { return nil }
            if id == "results" { frame.lists += 1; continue }
            if id == "query" {
                guard note(str(el, "AXSubrole") == "AXSearchField", "query:" + subrole(el)) else { return nil }
                frame.fields.append(el)
                frame.eligible = eligible(el, w)
            }
            guard window() == w else { return nil }
            guard let text = fieldValue(el), text.utf8.count <= 128 else { _ = note(false, "value"); return nil }
            switch id {
            case "query": frame.value = text
            case "heading": frame.namedResults = text == "Search Results"
            case "hit-0": frame.rows.append(text)
            default: frame.pages.append(text)
            }
        }
        guard window() == w else { return nil }
        return frame
    }

    func directChild(_ el: AXUIElement, _ parent: AXUIElement) -> Bool {
        attr(el, "AXParent").map { CFEqual($0, parent) } == true
    }

    func rectangle(_ el: AXUIElement) -> CGRect? {
        var point = CGPoint.zero
        var size = CGSize.zero
        guard let pos = attr(el, "AXPosition"), CFGetTypeID(pos) == AXValueGetTypeID(),
              let dim = attr(el, "AXSize"), CFGetTypeID(dim) == AXValueGetTypeID(),
              AXValueGetValue(pos as! AXValue, .cgPoint, &point),
              AXValueGetValue(dim as! AXValue, .cgSize, &size),
              size.width >= 2, size.height >= 2,
              point.x.isFinite, point.y.isFinite,
              (point.x + size.width).isFinite, (point.y + size.height).isFinite else { return nil }
        return CGRect(origin: point, size: size)
    }

    func inside(_ el: AXUIElement, _ w: AXUIElement) -> Bool {
        guard let outer = rectangle(w), let inner = rectangle(el) else { return false }
        return outer.contains(inner)
    }

    func eligible(_ field: AXUIElement, _ w: AXUIElement) -> Bool {
        str(field, "AXRole") == "AXTextField" && str(field, "AXSubrole") == "AXSearchField" &&
            str(field, "AXIdentifier") == "query" && directChild(field, w) &&
            child.report.note(agendaFlag(field, "AXEnabled"), "fieldEnabled") &&
            child.report.note(inside(field, w), "fieldInside") &&
            child.report.note(valueSettable(field), "fieldSettable") &&
            child.report.note(agendaFlag(field, "AXFocused", false), "fieldFocused")
    }

    func closeControl(_ el: AXUIElement, _ w: AXUIElement) -> Bool {
        str(el, "AXRole") == "AXButton" && str(el, "AXIdentifier") == "agenda-close" &&
            bound(el, to: w) && directChild(el, w) && isolated(el) &&
            agendaFlag(el, "AXEnabled") && inside(el, w)
    }

    func write(_ field: AXUIElement) -> Bool {
        guard let frame = observe(), frame.slot, frame.fields == [field],
              frame.eligible, frame.value == "", frame.rows.isEmpty, frame.lists == 0,
              eligible(field, frame.window), bound(field, to: frame.window), isolated(field),
              window() == frame.window, str(field, "AXSubrole") == "AXSearchField", fieldValue(field) == "",
              window() == frame.window, quiet() else { return false }
        written = field
        return valueWrite(field)
    }

    func finish(_ w: AXUIElement) -> Bool {
        guard child.turns.allowEntry(child.report),
              let target = originalClose,
              let frame = observe(), frame.window == w, frame.slot, frame.eligible,
              frame.fields.count == 1, frame.fields.first == written, frame.value == "Cedar", frame.lists == 1, frame.namedResults,
              frame.rows == ["Cedar 14:30 UTC ROOM7"], let app = owner,
              agendaPID(target, app.processIdentifier), closeControl(target, w),
              let kids = agendaNodes(w, kAXChildrenAttribute),
              kids == directNodes,
              window() == w, child.report.note(child.pending(), "pending"), quiet() else { return false }
        let status = AXUIElementPerformAction(target, kAXPressAction as CFString)
        guard child.report.note(status == .success, "press:" + statusName(status)) else { return false }
        return child.report.note(child.confirm(quiet), "confirm")
    }
}

func runViewer(_ digest: String, _ job: String) -> Never {
    let s = AgendaSession(digest, job)
    s.child.turns.install()
    var r = agendaTrial(start: s.start, observe: s.observe, quiet: s.quiet,
                        write: s.write, close: s.finish, pause: { timedSleep(200_000) })
    let pumps = s.child.turns.finish()
    if r.closed && !s.quiet() {
        r.closed = false
        r.stage = "close"
    }
    var row: [String: Any] = ["schema": "passive18", "launched": s.child.launched, "slot": r.slot,
        "setter": r.setter, "result": r.result, "closed": r.closed, "stage": r.stage]
    row["pumps"] = pumps
    row["child"] = r.closed ? s.child.fate : s.child.lastFate()
    if r.stage == "open", let first = s.child.report.first { row["failure"] = first.rawValue }
    // Past open, name a refused window check here instead of as an open failure.
    if !r.closed, let detail = s.child.report.detail ??
        (r.stage == "open" ? nil : s.child.report.first.map { "check:" + $0.rawValue }) { row["detail"] = detail }
    emit(r.closed ? .ok : .failed, row)
}

// MARK: background read and fill in a separate Chrome (docs/deskhand4.md)
// BEGIN chrome policy

// Our own page is a contact form. Below it stands one line per field, written by the page's input event, and one that
// says whether anything else in the form was used. A checkbox that is off counts as empty, one that is on holds "on",
// and its line also counts its input events: a second press would switch it off again.
struct ChromeField: Equatable {
    let label, role, text: String
    var box: Bool { role == "AXCheckBox" }
    var line: String { label + " heard: " }
    var start: String { line + (box ? "off, input events 0" : "empty") }
    var heard: String { line + (box ? "on, input events 1" : text.replacingOccurrences(of: "\n", with: " / ")) }
}
let chromePlan = [ChromeField(label: "Name", role: "AXTextField", text: "Cedar Test"),
                  ChromeField(label: "Email", role: "AXTextField", text: "cedar@example.invalid"),
                  ChromeField(label: "Phone", role: "AXTextField", text: "555-0100"),
                  ChromeField(label: "Message", role: "AXTextArea", text: "First line\nSecond line"),
                  ChromeField(label: "Send me a copy", role: "AXCheckBox", text: "on")]
let chromeRest = "Sent: no; changed otherwise: none"

/// A form: one of the two the helper knows, which are part of the signed code, or one from a plan (`planned`).
struct ChromeSite: Equatable {
    let name: String
    let url: String?            // nil: our own page, on this Mac at an address the worker picks
    let host: String            // the only one this Chrome can look up
    let height: Int             // of our window. A field below its edge counts as not visible, and then nothing is filled
    let fields: [ChromeField]
    let rest: String?           // the line that our page writes about everything else. nil: the page confirms nothing
    let still: [[String]]       // role and label of every other checkbox and radio button, in the page's order. All must stay off
    var planned = false         // address, labels and texts come from the plan file. All we leave alone must stay as it was at first
    var echoes: Bool { rest != nil }
    /// What a filled field may be called. "readBack" is less: Chrome showed the value in two looks, the page itself never said so.
    var proof: String { echoes ? "verified" : "readBack" }

    static let ours = ChromeSite(name: "ours", url: nil, host: "127.0.0.1", height: 600, fields: chromePlan, rest: chromeRest, still: [])
    /// A public page for practising. What is filled in is made up, and nothing is sent: its button is none of our fields.
    static let httpbin = ChromeSite(name: "httpbin", url: "https://httpbin.org/forms/post", host: "httpbin.org", height: 700, fields: [
        ChromeField(label: "Customer name", role: "AXTextField", text: "Cedar Test"),
        ChromeField(label: "Telephone", role: "AXTextField", text: "555-0100"),
        ChromeField(label: "E-mail address", role: "AXTextField", text: "cedar@example.invalid"),
        ChromeField(label: "Delivery instructions", role: "AXTextArea", text: "First line\nSecond line"),
        ChromeField(label: "Extra Cheese", role: "AXCheckBox", text: "on")], rest: nil, still: [
        ["AXRadioButton", "Small"], ["AXRadioButton", "Medium"], ["AXRadioButton", "Large"],
        ["AXCheckBox", "Bacon"], ["AXCheckBox", "Onion"], ["AXCheckBox", "Mushroom"]])
    /// What stands where our page's address would: the practice form's word, or the plan file's path.
    static func asked(_ word: String?, _ load: (String) -> Data? = chromePlanFile) -> ChromeSite? {
        guard let word = word else { return nil }
        if word == httpbin.name { return httpbin }
        if fixtureURL(word) { return ours }
        return load(word).flatMap { planned($0) }
    }

    /// {"url": ..., "fields": [{"label": ..., "kind": "line|lines|tick", "text": ...}]} and nothing else. No fields: only a look.
    static func planned(_ data: Data) -> ChromeSite? {
        guard let row = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any], Set(row.keys) == ["url", "fields"],
              let url = row["url"] as? String, let host = chromeHost(url),
              let list = row["fields"] as? [[String: String]], list.count <= CHROME_FIELDS else { return nil }
        var fields = [ChromeField]()
        for one in list {
            guard Set(one.keys) == ["label", "kind", "text"], let label = one["label"], let text = one["text"],
                  let role = ["line": "AXTextField", "lines": "AXTextArea", "tick": "AXCheckBox"][one["kind"]!],
                  !label.isEmpty, normalizeLabel(label) == label, label.count <= 120, chromePlain(label, lines: false),
                  !fields.contains(where: { $0.label == label }) else { return nil }
            if role == "AXCheckBox" { guard text == "on" else { return nil } } else {
                guard !text.isEmpty, text.count <= 2000, chromePlain(text, lines: role == "AXTextArea"), !chromeCard(text) else { return nil }
            }
            fields.append(ChromeField(label: label, role: role, text: text))
        }
        return ChromeSite(name: "form", url: url, host: host, height: 700, fields: fields, rest: nil, still: [], planned: true)
    }
}

let CHROME_FIELDS = 12

/// The host of an https address that Chrome would show exactly as it is written, or of our own page's. nil: any other address.
func chromeHost(_ url: String) -> String? {
    if fixtureURL(url) { return "127.0.0.1" }
    // No user, port, fragment or numeric address, and a path at least.
    guard url.utf8.count <= 1000,
          url.range(of: #"\Ahttps://([a-z0-9]([a-z0-9-]*[a-z0-9])?\.)+[a-z][a-z0-9-]*[a-z0-9]/[A-Za-z0-9._~!$&'()*+,;=:@%/?-]*\z"#, options: .regularExpression) != nil,
          let host = URLComponents(string: url)?.host, ![".local", ".internal", ".localhost", ".lan", ".arpa"].contains(where: { host.hasSuffix($0) }) else { return nil }
    return host
}

/// No control character, nor one that makes a text read differently from what it is. A new line only where it belongs.
func chromePlain(_ text: String, lines: Bool) -> Bool {
    text.unicodeScalars.allSatisfy { ![.control, .format, .lineSeparator, .paragraphSeparator].contains($0.properties.generalCategory) || (lines && $0 == "\n") }
}

/// Whether a text holds what could be a card's number: 13 to 19 digits in whole groups, with single blanks, dashes, dots or slashes
/// between the groups or none. More groups may stand before and after it, such as an expiry date or a security code.
func chromeCard(_ text: String) -> Bool {
    var groups = [[Int]](), gap = 1
    func sums(_ digits: [Int]) -> Bool {
        digits.reversed().enumerated().reduce(0) { sum, one in
            let twice = one.offset % 2 == 1 ? one.element * 2 : one.element
            return sum + (twice > 9 ? twice - 9 : twice)
        } % 10 == 0
    }
    func card() -> Bool {
        for first in groups.indices {
            var digits = [Int]()
            for group in groups[first...] {
                digits += group
                if digits.count > 19 { break }
                if digits.count >= 13 && sums(digits) { return true }
            }
        }
        return false
    }
    for letter in text {
        if let digit = letter.wholeNumberValue, (0...9).contains(digit) {
            if gap > 0 { groups.append([]) }
            groups[groups.count - 1].append(digit)
            gap = 0
            continue
        }
        gap += 1
        if gap == 1 && (letter.isWhitespace || "-.–/".contains(letter)) { continue }
        if card() { return true }
        groups = []
    }
    return card()
}

/// The plan file: ours alone, small, no link.
func chromePlanFile(_ path: String) -> Data? {
    guard path.range(of: #"\A/[A-Za-z0-9._/-]{1,240}/plan-[1-5]\.json\z"#, options: .regularExpression) != nil else { return nil }
    let file = open(path, O_RDONLY | O_NOFOLLOW | O_NONBLOCK | O_CLOEXEC)
    guard file >= 0 else { return nil }
    defer { close(file) }
    var info = stat()
    guard fstat(file, &info) == 0, info.st_mode & S_IFMT == S_IFREG, info.st_mode & 0o777 == 0o600, info.st_uid == getuid(),
          (1...65536).contains(info.st_size) else { return nil }
    var bytes = [UInt8](repeating: 0, count: Int(info.st_size))
    return read(file, &bytes, bytes.count) == bytes.count ? Data(bytes) : nil
}

// Everything a label can belong to counts when labels are matched, also what we can't fill. Buttons are no fields.
let chromeRoles: Set<String> = ["AXTextField", "AXTextArea", "AXComboBox", "AXPopUpButton", "AXCheckBox", "AXRadioButton",
                                "AXSlider", "AXIncrementor", "AXColorWell", "AXDateField", "AXTimeField"]

struct ChromeControl: Equatable {
    var role = "", labels = [String](), value: String?, usable = false
    var shown = true            // in the window's visible part. Only a plan's fields may lie outside, and are scrolled to
}

/// A checkbox's state in the plan's words. nil: not a state we know. A failed read is counted by whoever read it.
func chromeState(_ raw: AnyObject?) -> String? {
    guard let number = raw as? NSNumber else { return nil }
    return number == 0 ? "" : number == 1 ? "on" : number == 2 ? "mixed" : nil
}

/// What a control that we leave alone holds, only to compare two looks. An unknown kind of value is nil, and nil never passes.
func chromeSeen(_ role: String, _ raw: AnyObject?) -> String? {
    if ["AXCheckBox", "AXRadioButton"].contains(role) { return chromeState(raw) }
    if raw == nil { return "nothing" }
    if let text = raw as? String { return "text " + text }
    if let number = raw as? NSNumber { return "number \(number)" }
    return (raw as? Date).map { "date \($0.timeIntervalSince1970)" }
}

/// Where each planned field is among the page's controls, or why the form can't be filled and at which planned field.
/// Hidden and disabled controls count too, so a label they share is ambiguous.
func chromeFind(_ controls: [ChromeControl], _ plan: [ChromeField]) -> (found: [Int], why: String?, at: Int?) {
    var found = [Int]()
    for (i, field) in plan.enumerated() {
        let hits = controls.indices.filter { controls[$0].labels.contains(field.label) }
        guard hits.count == 1 else { return ([], hits.isEmpty ? "noMatch" : "manyMatches", i) }
        guard controls[hits[0]].role == field.role else { return ([], "wrongKind", i) }
        guard !found.contains(hits[0]) else { return ([], "sameField", i) }
        found.append(hits[0])
    }
    return (found, nil, nil)
}

/// A frame inside a planned page: a web area below the page's own one, whatever its address. Nothing in it is ever read, only
/// where it is and whose it is.
struct ChromeFrame {
    var host = "unknown"
    var box: CGRect?, around: CGRect?   // the frame's own page, and the element that holds it. nil: can't tell
    var place = [Int]()                 // its way down the tree, as child numbers

    /// Whether one box lies over a field. One that can't be read counts as over it, one without width or height doesn't.
    static func over(_ one: CGRect?, _ field: CGRect?) -> Bool {
        guard let field = field, let one = one else { return true }
        return one.width > 0 && one.height > 0 && one.minX < field.maxX && field.minX < one.maxX && one.minY < field.maxY && field.minY < one.maxY
    }
    /// Which of its two boxes is the one on the page isn't known, so either is enough, also if the other one is empty.
    func covers(_ field: CGRect?) -> Bool { ChromeFrame.over(box, field) || ChromeFrame.over(around, field) }
    /// What is compared between two looks. Not where it is: scrolling moves it.
    var kind: String { host + (box.map { " \(Int($0.width))x\(Int($0.height))" } ?? " ?") }
}

/// The host of a frame's address, without path or query: those can hold anything.
func chromeFrameHost(_ at: String) -> String {
    guard let parts = URLComponents(string: at), ["http", "https"].contains(parts.scheme?.lowercased() ?? ""), let host = parts.host,
          host.range(of: #"\A[A-Za-z0-9.-]{1,253}\z"#, options: .regularExpression) != nil else { return "unknown" }
    return host.lowercased()
}

/// Whether part of the form may be in a frame: one lies between the page's first and last control, buttons included, or the page
/// has no field of its own. By place in the tree, because `view` finds things level by level and not in the page's order.
func chromeIncomplete(_ frames: [[Int]], _ controls: [[Int]], _ buttons: [[Int]]) -> Bool {
    if controls.isEmpty { return !frames.isEmpty }
    let all = (controls + buttons).sorted { $0.lexicographicallyPrecedes($1) }
    return frames.contains { all.first!.lexicographicallyPrecedes($0) && $0.lexicographicallyPrecedes(all.last!) }
}

// What ends the whole kit. Anything else is an ordinary failure of one try.
enum ChromeEnd: String {
    case foreground, prompt, promptUnreadable, otherPage, otherProcess, notOurs, identity, launchUnknown,
         launchRefused, exitedEarly, notQuit, quitForced, childrenLeft, othersChanged,
         symbolMissing, controlFailed, controlInvalid, trustUnclear, trustShared,
         notItself, extraDescriptors, wrongArguments, listener, listenersUnknown
}

enum ChromeStop: Equatable {
    case end(ChromeEnd), fail(String)
}

struct ChromeOptions: Equatable {
    let fill: Bool, site: ChromeSite, url: String, profile: String
    let page, settle, launch: Int   // seconds
    let axSwitch: Bool
    let keep: Bool                  // leave the filled window to a person

    // probe|fill URL|httpbin|PLAN PROFILE PAGE SETTLE LAUNCH attribute|switch [keep]
    init?(_ a: [String], profileOK: (String) -> Bool, load: (String) -> Data? = chromePlanFile) {
        guard a.count == 7 || a.count == 8 && a[7] == "keep", ["probe", "fill"].contains(a[0]),
              let site = ChromeSite.asked(a[1], load), profileOK(a[2]),
              let page = Int(a[3]), (5...40).contains(page), let settle = Int(a[4]), (1...15).contains(settle),
              let launch = Int(a[5]), (5...30).contains(launch), ["attribute", "switch"].contains(a[6]) else { return nil }
        fill = a[0] == "fill"
        keep = a.count == 8
        // Only a plan can come without fields, and only for a look; only a plan's filled form is left to a person.
        guard !fill || !site.fields.isEmpty, !keep || fill && site.planned else { return nil }
        self.site = site
        url = site.url ?? a[1]
        profile = a[2]
        (self.page, self.settle, self.launch) = (page, settle, launch)
        axSwitch = a[6] == "switch"
    }

    // No Keychain, first-run or default-browser question, no sync, updates or
    // device discovery. Every host name but the site's own fails to resolve; our own page needs none.
    // Our window lies under the front one. Chrome then calls the page hidden and stops drawing it, the likely reason
    // why our reads of it stayed old, so it is told to treat a covered window like one in view.
    // No window by itself (PageOpener opens ours) and no DevTools port, only the pipe on descriptors 3 and 4.
    var arguments: [String] {
        ["--user-data-dir=" + profile, "--use-mock-keychain", "--no-first-run", "--no-default-browser-check",
         "--disable-search-engine-choice-screen", "--disable-sync", "--disable-extensions", "--disable-default-apps",
         "--disable-background-networking", "--disable-component-update", "--disable-breakpad",
         "--disable-notifications", "--disable-features=MediaRouter,DialMediaRouteProvider",
         "--host-resolver-rules=MAP * ~NOTFOUND , EXCLUDE " + site.host,
         "--disable-backgrounding-occluded-windows", "--window-position=60,60", "--window-size=900,\(site.height)"]
            + (axSwitch ? ["--force-renderer-accessibility"] : []) + ["--no-startup-window", "--remote-debugging-pipe"]
    }
}

struct ChromeView {
    let site: ChromeSite
    init(_ site: ChromeSite) { self.site = site }
    var stop: ChromeStop?
    var unread = 0                      // reads that failed; what they would have shown is unknown, not absent
    var windows = 0, ours = 0
    var found = [ChromeControl]()       // in the plan's order; empty if `why` says what is wrong
    var why: String?, at: Int?
    var same = true
    var texts = [String]()
    var others = [ChromeControl]()      // every control that isn't planned, in the page's order, with what chromeSeen says of it
    var frames = [ChromeFrame]()        // only in a planned page: the others refuse any frame
    var spots = [CGRect?]()             // where the planned fields are, if there are frames
    var incomplete = false

    /// Whether a frame may lie over planned field i.
    func covered(_ i: Int) -> Bool { frames.contains { $0.covers(spots.indices.contains(i) ? spots[i] : nil) } }

    /// Whether all we leave alone is as it must be: the boxes and radio buttons we know, all off, and everything as in `start`.
    func untouched(_ start: [ChromeControl]?) -> Bool {
        if let rest = site.rest { return texts.contains(rest) }
        if site.planned { return moved(start) == nil }
        let boxes = others.filter { ["AXCheckBox", "AXRadioButton"].contains($0.role) }
        return boxes.map { [$0.role] + $0.labels } == site.still && boxes.allSatisfy { $0.value == "" }
            && others.allSatisfy { $0.value != nil } && (start == nil || others == start!)
    }

    /// The first control we leave alone that isn't as it was in `start`: its label, or its role if it has none.
    func moved(_ start: [ChromeControl]?) -> String? {
        guard let start = start, start != others else { return nil }
        let at = zip(start, others).enumerated().first { $0.element.0 != $0.element.1 }?.offset ?? min(start.count, others.count)
        // One that is gone is named by what it was, a new one by what it is.
        let one = others.count < start.count || at >= others.count ? start[at] : others[at]
        return String((one.labels.first ?? one.role).prefix(120))
    }

    /// The first thing that isn't as it must be once the first `filled` fields are filled, and the planned field it is about.
    /// `start`: the other controls when the form was first found ready, nil until then.
    func wrong(_ filled: Int, _ start: [ChromeControl]? = nil) -> (why: String, at: Int?)? {
        if unread > 0 { return ("unreadable", nil) }
        if windows == 0 { return ("noWindow", nil) }
        if ours != 1 { return (ours == 0 ? "noPage" : "manyPages", nil) }
        if let why = why { return (why, at) }
        guard same, found.count == site.fields.count else { return ("fieldChanged", nil) }
        if site.planned {
            // Nothing to fill in or to list: not loaded yet, or no form. And a value of an unknown kind can't be compared later.
            if found.isEmpty && others.isEmpty { return ("noControls", nil) }
            if others.contains(where: { $0.value == nil }) { return ("restUnknown", nil) }
        }
        for (i, field) in site.fields.enumerated() {
            let done = i < filled
            if !done && !found[i].usable { return ("notEligible", i) }
            if found[i].value != (done ? field.text : "") { return (done ? "valueMismatch" : "notEmpty", i) }
            if site.echoes && texts.filter({ $0.hasPrefix(field.line) }) != [done ? field.heard : field.start] { return ("mirrorMismatch", i) }
        }
        return untouched(start) ? nil : ("restChanged", nil)
    }

    /// Whether this look shows planned field i filled: the element we chose, its exact value, and our own page heard it.
    func holds(_ i: Int) -> Bool {
        let field = site.fields[i]
        return unread == 0 && ours == 1 && same && found.count == site.fields.count && found[i].value == field.text
            && (!site.echoes || texts.filter { $0.hasPrefix(field.line) } == [field.heard])
    }
}

struct ChromeReceipt {
    var stage = "launch"
    var fields: [String]   // untouched, uncertain (a write was tried), or the site's `proof` (the last look before the stop shows it)
    init(_ site: ChromeSite) { fields = site.fields.map { _ in "untouched" } }
    var failure: String?, at: Int?, end: ChromeEnd?
    var other: String?     // the control we leave alone that changed
    var frames = [ChromeFrame](), framesChanged = false, incomplete = false   // of the last look without a failed read
    var kept = false       // the window is still open and belongs to a person now
    var bound = false, quit = false, done = false
    var marks = [String: Int]()

    var setter: String {
        let states = Set(fields)
        if fields.isEmpty { return "untouched" }
        return states.count == 1 ? fields[0] : states.contains("uncertain") ? "uncertain" : "partial"
    }

    /// What the report says about a planned page's frames.
    var embedded: [String: Any] {
        ["frameCount": frames.count, "framesChanged": framesChanged, "formMayBeIncomplete": incomplete,
         "frames": frames.prefix(20).map { one -> [String: Any] in
             ["host": one.host].merging(one.box.map { ["width": Int($0.width), "height": Int($0.height)] } ?? [:] as [String: Any]) { a, _ in a }
         }]
    }

    mutating func note(_ stop: ChromeStop) {
        switch stop {
        case .end(let why): if end == nil { end = why }
        case .fail(let why): if failure == nil { failure = why }
        }
    }
}

protocol ChromeWorld: AnyObject {
    var bound: Bool { get }
    func seconds() -> Double
    func check() -> ChromeStop?             // front app, prompts, idle, time limit
    func launch() -> ChromeStop?
    func prepare()                          // open our page once, ask Chrome for its page tree
    func view(record: Bool) -> ChromeView
    func show(_ i: Int) -> Bool             // scroll to planned field i of the last view
    func write(_ i: Int) -> Bool            // planned field i of the last view, once
    func pause()
    func audit() -> ChromeStop?             // nothing of ours listens for connections
    func quit() -> [ChromeStop]             // our instance only; empty means confirmed gone
    func untouched() -> ChromeStop?         // a moment later: everybody else's Chrome still runs
    func settled() -> ChromeStop?           // front app and prompts after the quit
}

/// One try. Whatever stops it, our own Chrome is asked to quit and that is confirmed. The one exception: `keep`, once something
/// may be filled and nothing ended the kit. Then a person has the window, and `chromeKeep` waits for its end.
func chromeTry(_ options: ChromeOptions, _ world: ChromeWorld) -> ChromeReceipt {
    let site = options.site
    var r = ChromeReceipt(site)
    var last = ChromeView(site)   // the latest look of the try itself, not the one recorded afterwards
    var start: [ChromeControl]?   // what we leave alone, as it was when the form was first found ready
    var first: [String]?          // the frames then. More, fewer or others later stop nothing, but are reported
    func saw(_ view: ChromeView) {
        guard view.unread == 0 else { return }
        (r.frames, r.incomplete) = (view.frames, view.incomplete)
        if let first = first, view.frames.map({ $0.kind }).sorted() != first { r.framesChanged = true }
    }
    func mark(_ name: String) { if r.marks[name] == nil { r.marks[name] = Int(world.seconds() * 1000) } }

    func failed(_ wrong: (why: String, at: Int?)) -> ChromeStop {
        r.at = wrong.at
        if site.planned && wrong.why == "restChanged" { r.other = last.moved(start) }
        return .fail(wrong.why)
    }

    // Poll until the first `filled` fields are filled and all else is as it was, checking the guards around every look.
    // `shown`: a planned field that must be in view as well.
    func wait(_ limit: Int, _ filled: Int, shown: Int? = nil) -> ChromeStop? {
        let since = world.seconds()
        while true {
            if let stop = world.check() { return stop }
            let view = world.view(record: false)
            last = view
            saw(view)
            if view.windows > 0 { mark("window") }
            if view.ours > 0 { mark("page") }
            if !view.found.isEmpty { mark("fields") }
            if let stop = view.stop ?? world.check() { return stop }
            guard let wrong = view.wrong(filled, start) ?? shown.flatMap({ view.found[$0].shown ? nil : ("notShown", $0) }) else { return nil }
            if world.seconds() - since >= Double(limit) { return failed(wrong) }
            world.prepare()
            world.pause()
        }
    }

    func body() -> ChromeStop? {
        if let stop = world.check() { return stop }
        if let stop = world.launch() { return stop }
        mark("launched")
        r.stage = "page"
        if let stop = wait(options.page, 0) { return stop }
        if site.planned {
            // Nobody told us what belongs to this page, so it counts as loaded once it stayed the same for a second.
            let since = world.seconds()
            var seen: [ChromeControl]
            repeat {
                if world.seconds() - since >= Double(options.page) { return failed(("stillChanging", nil)) }
                seen = last.others
                for _ in 0..<4 { world.pause() }
                if let stop = wait(options.page, 0) { return stop }
            } while last.others != seen
        }
        start = last.others
        first = last.frames.map { $0.kind }.sorted()
        mark("ready")
        guard options.fill else { return nil }
        for i in site.fields.indices {
            r.stage = "field"
            // All of them again before each write: the whole form must be fillable before the first one.
            let view = world.view(record: false)
            last = view
            saw(view)
            if let stop = view.stop { return stop }
            if let wrong = view.wrong(i, start) { return failed(wrong) }
            if let stop = world.check() { return stop }
            if !view.found[i].shown {
                r.stage = "scroll"
                guard site.planned, world.show(i) else { return failed(("notShown", i)) }
                if let stop = wait(options.settle, i, shown: i) { return stop }
            }
            // Only this field: a box fixed to the window's corner would stop good tries while the page scrolls.
            if last.covered(i) { return failed(("frameCovers", i)) }
            r.stage = "write"
            r.fields[i] = "uncertain"
            mark("write\(i + 1)")
            guard world.write(i) else { return failed(("writeRefused", i)) }
            r.stage = "readback"
            if let stop = wait(options.settle, i + 1) { return stop }
            if last.covered(i) { return failed(("frameCovers", i)) }
            if !site.echoes {
                // Chrome reports a new state before the page has answered, and the page can still undo it. So it must hold a second later.
                for _ in 0..<4 { world.pause() }
                let again = world.view(record: false)
                last = again
                saw(again)
                if let stop = again.stop ?? world.check() { return stop }
                if let wrong = again.wrong(i + 1, start) { return failed(wrong) }
                if again.covered(i) { return failed(("frameCovers", i)) }
            }
            r.fields[i] = site.proof
        }
        mark(site.proof)
        return nil
    }

    if let stop = body() {
        r.note(stop)
        // Whatever stopped it: one that had passed keeps its word only if the last look still shows it.
        for i in site.fields.indices where r.fields[i] == site.proof && !last.holds(i) { r.fields[i] = "uncertain" }
    } else {
        r.stage = "complete"
    }
    r.bound = world.bound
    // Record what is there on success and on failure, unless the kit must end.
    if world.bound && r.end == nil {
        let view = world.view(record: true)
        saw(view)
        if let stop = view.stop { r.note(stop) }
    }
    if world.bound, let stop = world.audit() { r.note(stop) }
    if options.keep && world.bound && r.end == nil && r.setter != "untouched" {
        // The same questions as after a quit. Only if all is well does the window stay.
        if let stop = world.untouched() { r.note(stop) }
        if let stop = world.settled() { r.note(stop) }
        if r.end == nil {
            r.kept = true
            mark("end")
            r.done = r.stage == "complete" && r.failure == nil
            return r
        }
    }
    mark("quit")
    let left = world.quit()
    left.forEach { r.note($0) }
    r.quit = left.isEmpty
    r.bound = world.bound
    if let stop = world.untouched() { r.note(stop) }
    if let stop = world.settled() { r.note(stop) }
    mark("end")
    r.done = r.stage == "complete" && r.failure == nil && r.end == nil && r.quit
    return r
}
/// All that is possible once a person has the window: ask whether Chrome still runs and how many windows it has, rest, and
/// close a Chrome that has none. Nothing here can reach the page.
protocol ChromeKept: AnyObject {
    func alive() -> Bool
    func windows() -> Int?      // nil: can't tell
    func rest()
    func close()                // our instance, and its empty-start profile once it is gone
}

/// No time limit. Only three looks in a row that surely found no window end the wait; one that can't tell starts the count again.
func chromeKeep(_ kept: ChromeKept) {
    var none = 0
    while kept.alive() && none < 3 {
        kept.rest()
        none = kept.windows() == 0 ? none + 1 : 0
    }
    kept.close()
}

/// How many pages an answer to `Target.getTargets` lists. nil: can't tell, because it isn't a whole, well-formed list.
/// Such an answer also holds the pages' titles and addresses. Only the word `type` is looked at.
func chromePages(_ answer: [String: Any]?) -> Int? {
    guard let answer = answer, answer["error"] == nil, let result = answer["result"] as? [String: Any],
          let rows = result["targetInfos"] as? [[String: Any]] else { return nil }
    let kinds = rows.compactMap { $0["type"] as? String }
    return kinds.count == rows.count ? kinds.filter { $0 == "page" }.count : nil
}
// END chrome policy

// MARK: a limit for the whole Chrome try

/// Longer than the longest normal run (up to 100 s, then about 46 s of closing), shorter than the worker's 180 s.
let CHROME_LIMIT = 165.0

/// Ends this program if its main thread is stuck: one report line with the step it was at, then an immediate exit. That closes
/// Chrome's pipe, so a Chrome that has run should end by itself. Only a child that never ran is killed.
/// It runs on its own thread and shares three words with the main thread. It takes no lock, and the lines are made beforehand,
/// because the main thread may be stuck while it holds one.
final class Watchdog: @unchecked Sendable {
    enum Step: Int32, CaseIterable {
        case parent, permission, signature, control, question, check, start, identity, resume, appear, ask, look, write, audit, quit, after, report
    }
    // The third word: no child that never ran, or its pid, or one of these.
    static let none: Int32 = 0
    static let between: Int32 = -1   // being started or resumed: nobody can say yet whether it has run
    static let taken: Int32 = -2     // the watchdog has fired
    static let off: Int32 = -3       // the try is over and a person has the window: it never fires again
    private let step = UnsafeMutablePointer<Int32>.allocate(capacity: 3)
    private let begun: UnsafeMutablePointer<Int32>, child: UnsafeMutablePointer<Int32>

    init() {
        step.initialize(repeating: 0, count: 3)
        begun = step + 1
        child = step + 2
    }

    /// The main thread does nothing more once the watchdog has fired.
    private func park() -> Never { while true { sleep(1) } }

    private func put(_ word: UnsafeMutablePointer<Int32>, _ value: Int32) {
        word.pointee = value
        OSMemoryBarrier()   // seen by the watchdog before we read whether it has fired
        if child.pointee == Watchdog.taken { park() }
    }

    func at(_ now: Step) { put(step, now.rawValue) }
    /// Called right before planned field `i` is written.
    func writing(_ i: Int) { put(begun, Int32(i) + 1) }

    private func change(_ old: Int32, _ new: Int32) {
        if !OSAtomicCompareAndSwap32Barrier(old, new, child) { park() }
    }
    func starting() { change(Watchdog.none, Watchdog.between) }
    func started(_ pid: pid_t?) { change(Watchdog.between, pid ?? Watchdog.none) }
    /// Resume a child that never ran. From here on the watchdog leaves it alone.
    func resume(_ pid: pid_t) -> Bool {
        change(pid, Watchdog.between)
        let ok = kill(pid, SIGCONT) == 0
        change(Watchdog.between, ok ? Watchdog.none : pid)
        return ok
    }
    /// From here on nothing ends this program from inside. Only once no child is left that never ran.
    func rest() { change(Watchdog.none, Watchdog.off) }
    /// Called after the kill and before the wait: once the child is reaped, its pid can belong to somebody else.
    func killed(_ pid: pid_t) { if child.pointee != Watchdog.none { change(pid, Watchdog.none) } }

    /// The whole report of a try that got stuck. A field whose write had begun may be filled.
    static func line(_ mode: String, _ site: ChromeSite, _ step: Step, _ begun: Int) -> String {
        let row: [String: Any] = ["schema": "chrome3", "mode": mode, "site": site.name, "stage": "\(step)", "end": "stuck", "reason": "stuck", "exit": 6,
            "quit": false, "done": false, "setter": begun == 0 ? "untouched" : "uncertain",
            "fields": site.fields.enumerated().map { ["label": $1.label, "state": $0 < begun ? "uncertain" : "untouched"] }]
        // A new line first: the main thread may have written half a line.
        return "\n" + String(decoding: try! JSONSerialization.data(withJSONObject: row, options: [.sortedKeys]), as: UTF8.self) + "\n"
    }

    /// `limit` counts from the start of this program.
    /// It starts before the arguments are checked, so it looks for the site's word by itself: PROGRAM --chrome-try MODE URL|httpbin|PLAN ...
    func start(_ mode: String, site: ChromeSite = .asked(CommandLine.arguments.dropFirst(3).first) ?? .ours, limit: Double = CHROME_LIMIT) {
        let wide = site.fields.count + 1
        let lines = UnsafeMutablePointer<UnsafeMutablePointer<CChar>>.allocate(capacity: Step.allCases.count * wide)
        for step in Step.allCases {
            for n in 0..<wide { (lines + Int(step.rawValue) * wide + n).initialize(to: strdup(Watchdog.line(mode, site, step, n))) }
        }
        let until = nativeStart + UInt64(limit * 1e9), last = Step.report.rawValue
        let step = self.step, begun = self.begun, child = self.child
        Thread.detachNewThread {
            while ticks() < until { usleep(50_000) }
            // A child is between two states for a moment only, unless the call itself is stuck. Then it may have run, and it stays.
            var held = child.pointee
            while true {
                OSMemoryBarrier()
                held = child.pointee
                if held == Watchdog.off { return }
                if held == Watchdog.between && ticks() < until + 1_000_000_000 { usleep(1000); continue }
                if OSAtomicCompareAndSwap32Barrier(held, Watchdog.taken, child) { break }
            }
            if held > 1 { _ = kill(held, SIGKILL) }
            // At the last step the full report may be out already. It stands; half of one counts as no answer.
            if step.pointee != last {
                let text = lines[Int(step.pointee) * wide + Int(begun.pointee)]
                _ = Darwin.write(1, text, strlen(text))
            }
            _exit(6)
        }
    }
}
let watchdog = Watchdog()

private let chromeID = "com.google.Chrome"
private let chromeTeam = "EQHXZ8M8AV"
private let chromePath = "/Applications/Google Chrome.app"

private struct ProcessMark: Equatable {
    let pid: pid_t, seconds, micros: UInt64

    init?(_ pid: pid_t) {
        var info = proc_bsdinfo()
        let size = Int32(MemoryLayout<proc_bsdinfo>.size)
        guard pid > 1, proc_pidinfo(pid, PROC_PIDTBSDINFO, 0, &info, size) == size, info.pbi_status != UInt32(SZOMB)
        else { return nil }
        self.pid = pid
        (seconds, micros) = (info.pbi_start_tvsec, info.pbi_start_tvusec)
    }

    var alive: Bool { ProcessMark(pid) == self }

    /// The program's file name only: no path, no arguments.
    var program: String {
        var name = [CChar](repeating: 0, count: 4096)
        return proc_pidpath(pid, &name, 4096) > 0 ? (String(cString: name) as NSString).lastPathComponent : "?"
    }
}

func chromeProfile(_ path: String) -> Bool {
    var info = stat()
    guard let real = realpath(path, nil) else { return false }
    defer { free(real) }
    return path.range(of: #"\A/[A-Za-z0-9._/-]{1,240}/profile-[1-5]\z"#, options: .regularExpression) != nil
        && String(cString: real) == path && lstat(path, &info) == 0
        && info.st_mode & S_IFMT == S_IFDIR && info.st_mode & 0o777 == 0o700 && info.st_uid == getuid()
        && (try? FileManager.default.contentsOfDirectory(atPath: path)) == []
}

/// The arguments a process was started with, or nil.
func processArguments(_ pid: pid_t) -> [String]? {
    var name = [CTL_KERN, KERN_PROCARGS2, pid]
    var size = 0
    guard sysctl(&name, 3, nil, &size, nil, 0) == 0, size > 4 else { return nil }
    var raw = [UInt8](repeating: 0, count: size)
    guard sysctl(&name, 3, &raw, &size, nil, 0) == 0, size > 4 else { return nil }
    let count = raw.withUnsafeBytes { Int($0.loadUnaligned(as: Int32.self)) }
    var at = 4
    while at < size && raw[at] != 0 { at += 1 }   // executable path
    while at < size && raw[at] == 0 { at += 1 }
    guard count > 0, at < size else { return nil }
    let parts = raw[at..<size].split(separator: 0, maxSplits: count, omittingEmptySubsequences: false)
    guard parts.count >= count else { return nil }
    return parts.prefix(count).map { String(decoding: $0, as: UTF8.self) }
}

// MARK: starting a program that is responsible for itself

/// Both are private calls. A macOS that lacks either one stops the run before anything starts.
struct Responsibility {
    typealias Get = @convention(c) (pid_t) -> pid_t
    typealias Set = @convention(c) (UnsafeMutablePointer<posix_spawnattr_t?>, Int32) -> Int32
    let of: Get, disclaim: Set
    init?() {
        let any = UnsafeMutableRawPointer(bitPattern: -2)   // RTLD_DEFAULT
        guard let get = dlsym(any, "responsibility_get_pid_responsible_for_pid"),
              let set = dlsym(any, "responsibility_spawnattrs_setdisclaim") else { return nil }
        of = unsafeBitCast(get, to: Get.self)
        disclaim = unsafeBitCast(set, to: Set.self)
    }
}

/// Start suspended: no instruction of the program runs before SIGCONT. It gets descriptors 0-2 on /dev/null and `ends` as 3 and 4.
func spawnSuspended(_ path: String, _ arguments: [String], ends: (Int32, Int32)?, own: Responsibility?) -> pid_t? {
    var attr: posix_spawnattr_t?, files: posix_spawn_file_actions_t?
    guard posix_spawnattr_init(&attr) == 0 else { return nil }
    defer { posix_spawnattr_destroy(&attr) }
    guard posix_spawn_file_actions_init(&files) == 0 else { return nil }
    defer { posix_spawn_file_actions_destroy(&files) }
    // Signals we ignore or block would stay ignored in the child.
    var all = sigset_t(), none = sigset_t()
    sigfillset(&all); sigemptyset(&none)
    let flags = POSIX_SPAWN_START_SUSPENDED | POSIX_SPAWN_CLOEXEC_DEFAULT | POSIX_SPAWN_SETSIGDEF | POSIX_SPAWN_SETSIGMASK
    var ok = posix_spawnattr_setflags(&attr, Int16(flags)) == 0
        && posix_spawnattr_setsigdefault(&attr, &all) == 0 && posix_spawnattr_setsigmask(&attr, &none) == 0
        && posix_spawn_file_actions_addopen(&files, 0, "/dev/null", O_RDONLY, 0) == 0
        && posix_spawn_file_actions_addopen(&files, 1, "/dev/null", O_WRONLY, 0) == 0
        && posix_spawn_file_actions_addopen(&files, 2, "/dev/null", O_WRONLY, 0) == 0
        && posix_spawn_file_actions_addchdir_np(&files, "/") == 0
    if let ends = ends {
        ok = ok && posix_spawn_file_actions_adddup2(&files, ends.0, 3) == 0 && posix_spawn_file_actions_adddup2(&files, ends.1, 4) == 0
    }
    if let own = own { ok = ok && own.disclaim(&attr, 1) == 0 }
    guard ok else { return nil }
    // Not our own environment: it names this employee and this job. An app opened normally would not see it either.
    let mine = ProcessInfo.processInfo.environment
    let env = ["HOME", "USER", "LOGNAME", "SHELL", "TMPDIR"].compactMap { k in mine[k].map { "\(k)=\($0)" } } + ["PATH=/usr/bin:/bin:/usr/sbin:/sbin"]
    var argv = ([path] + arguments).map { strdup($0) } + [nil], envp = env.map { strdup($0) } + [nil]
    defer { argv.forEach { free($0) }; envp.forEach { free($0) } }
    var pid: pid_t = 0
    watchdog.starting()
    let child = posix_spawn(&pid, path, &files, &attr, &argv, &envp) == 0 ? pid : nil
    watchdog.started(child)
    return child
}

/// Only for a child that never ran, or for our own question. Waits up to 5 s for it to end; one that is still there
/// is added to `left` by name. It is never waited for without a limit: a helper that hangs reports nothing.
func discard(_ pid: pid_t, _ left: inout [String]) {
    // Read first: a process on its way out may not tell any more.
    let mark = ProcessMark(pid), name = mark?.program ?? "?"
    kill(pid, SIGKILL)
    watchdog.killed(pid)
    let until = ticks() + 5_000_000_000
    var status: Int32 = 0
    while true {
        let got = waitpid(pid, &status, WNOHANG)
        if got == pid || (got < 0 && errno != EINTR) { return }   // an error: we have no such child any more
        if ticks() >= until { break }
        usleep(20_000)
    }
    let began = mark.map { String($0.seconds) } ?? "?"   // seconds since 1970
    left.append("\(name) pid \(pid) started \(began)")
}

/// A child started WITHOUT the setting must belong to the same process as we do. If it is already its own, "Chrome is
/// responsible for itself" would say nothing about the setting.
func controlStop(_ left: inout [String]) -> ChromeEnd? {
    guard let r = Responsibility() else { return .symbolMissing }
    guard let plain = spawnSuspended("/usr/bin/true", [], ends: nil, own: nil) else { return .controlFailed }
    let owner = r.of(plain)
    discard(plain, &left)
    guard owner > 0 && owner != plain && owner == r.of(getpid()) else { return .controlInvalid }
    return left.isEmpty ? nil : .childrenLeft
}

// Asks macOS whether it may use Accessibility, without a question on screen. Exit status 10 is yes, 11 is no.
private let trustProgram = "/usr/bin/osascript"
private let trustArguments = ["-l", "JavaScript", "-e", "ObjC.import('stdlib'); "
    + "ObjC.bindFunction('AXIsProcessTrusted', ['bool', []]); $.exit($.AXIsProcessTrusted() ? 10 : 11)"]

/// How one question ended, in plain words for the report: "exit 10", "signal 9", "timeout", or
/// "notStarted", "notContinued", "lost" (it could not be waited for).
private func askTrust(_ own: Responsibility?, _ left: inout [String]) -> String {
    guard let pid = spawnSuspended(trustProgram, trustArguments, ends: nil, own: own) else { return "notStarted" }
    guard watchdog.resume(pid) else { discard(pid, &left); return "notContinued" }
    let until = ticks() + 5_000_000_000
    var status: Int32 = 0
    while ticks() < until {
        let got = waitpid(pid, &status, WNOHANG)
        if got == pid { return status & 0x7f == 0 ? "exit \((status >> 8) & 0xff)" : "signal \(status & 0x7f)" }
        if got < 0 && errno != EINTR { return "lost" }
        usleep(20_000)
    }
    discard(pid, &left)
    return "timeout"
}

/// Our Accessibility permission must not reach a program started with the setting. A plain start has to get a yes
/// first, or the no would prove nothing. Both are always asked, and `said` keeps what came back, the plain start's first.
func trustStop(_ left: inout [String]) -> (why: ChromeEnd?, said: [String]) {
    guard let own = Responsibility() else { return (.symbolMissing, []) }
    let said = [askTrust(nil, &left), askTrust(own, &left)]
    if said == ["exit 10", "exit 11"] { return (nil, said) }
    return (said == ["exit 10", "exit 10"] ? .trustShared : .trustUnclear, said)
}

private func descriptorRows(_ pid: pid_t) -> [proc_fdinfo]? {
    let one = MemoryLayout<proc_fdinfo>.stride
    var room = 256
    while room <= 65536 {
        var rows = [proc_fdinfo](repeating: proc_fdinfo(), count: room)
        let size = Int(proc_pidinfo(pid, PROC_PIDLISTFDS, 0, &rows, Int32(room * one)))
        guard size > 0 else { return nil }
        if size < room * one { return Array(rows.prefix(size / one)) }
        room *= 4   // a full buffer may be a cut one
    }
    return nil
}

/// How many TCP sockets of these processes wait for connections, or nil if that can't be told.
private func listeners(_ marks: [ProcessMark]) -> Int? {
    var count = 0
    for mark in marks {
        guard let rows = descriptorRows(mark.pid) else {
            if mark.alive { return nil }
            continue
        }
        for row in rows where row.proc_fdtype == UInt32(PROX_FDTYPE_SOCKET) {
            var s = socket_fdinfo()
            let size = Int32(MemoryLayout<socket_fdinfo>.size)
            guard proc_pidfdinfo(mark.pid, row.proc_fd, PROC_PIDFDSOCKETINFO, &s, size) == size else {
                // Closed since the list was read is fine, unreadable isn't.
                if errno == EBADF || !mark.alive { continue }
                return nil
            }
            if s.psi.soi_kind == Int32(SOCKINFO_TCP) && s.psi.soi_proto.pri_tcp.tcpsi_state == Int32(TSI_S_LISTEN) { count += 1 }
        }
    }
    return count
}

/// Our own Chrome over its pipe: open one window that isn't activated, count the pages while a person has it, and close Chrome.
/// Nothing else is asked.
/// Messages are JSON, each ended by a zero byte.
private final class PageOpener: @unchecked Sendable {
    private let lock = NSLock()
    private var stored = "notAsked", toChrome: Int32 = -1
    private(set) var closing = "notAsked"
    private var counting = 3, waiting = false, answer: [String: Any]?   // the last count's id, whether it is still open, its answer
    private func locked<T>(_ body: () -> T) -> T { lock.lock(); defer { lock.unlock() }; return body() }
    var state: String { locked { stored } }

    func attach(write: Int32, read: Int32) {
        signal(SIGPIPE, SIG_IGN)   // a Chrome that is gone must not end us before we report
        toChrome = write
        Thread.detachNewThread {
            var held = Data(), part = [UInt8](repeating: 0, count: 65536)
            while true {
                let n = Darwin.read(read, &part, part.count)
                if n < 0 && errno == EINTR { continue }
                guard n > 0 else { return }
                held.append(contentsOf: part[0..<n])
                while let end = held.firstIndex(of: 0) {
                    self.take(Data(held[held.startIndex..<end]))
                    held = Data(held[(end + 1)...])
                }
                if held.count > 8 << 20 { self.locked { self.stored = "tooLong" }; return }
            }
        }
    }

    private func send(_ id: Int, _ name: String, _ params: [String: Any] = [:]) -> Bool {
        guard toChrome >= 0 else { return false }
        let data = try! JSONSerialization.data(withJSONObject: ["id": id, "method": name, "params": params]) + [0]
        return data.withUnsafeBytes { raw in
            var at = 0
            while at < raw.count {
                let n = Darwin.write(toChrome, raw.baseAddress! + at, raw.count - at)
                if n < 0 && errno == EINTR { continue }
                if n <= 0 { return false }
                at += n
            }
            return true
        }
    }

    private func take(_ data: Data) {
        // Events have no id; only answers to our own requests count.
        guard let row = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any], let id = row["id"] as? Int else { return }
        locked {
            if id == 1, stored == "greeted" { stored = row["result"] == nil ? "refused" : "answered" }
            if id == 2, stored == "asked" { stored = row["result"] == nil ? "refused" : "opened" }
            if id == counting, waiting { (waiting, answer) = (false, row) }
        }
    }

    /// Called on every look: waits for a first answer, then asks for the page once.
    func ask(_ page: String) {
        func step(_ next: String, _ id: Int, _ name: String, _ params: [String: Any] = [:]) {
            locked { stored = next }
            if !send(id, name, params) { locked { stored = "sendFailed" } }
        }
        switch state {
        case "notAsked": step("greeted", 1, "Browser.getVersion")
        case "answered": step("asked", 2, "Target.createTarget", ["url": page, "newWindow": true, "background": true])
        default: break
        }
    }

    /// How many pages Chrome has now. nil: no usable answer within 2 s. One that comes later is dropped, and until it has come
    /// nothing is asked again: a pipe full of questions would block this program.
    func pages() -> Int? {
        let id: Int? = locked {
            if waiting { return nil }
            (counting, waiting, answer) = (counting + 1, true, nil)
            return counting
        }
        guard let id = id, send(id, "Target.getTargets") else { return nil }
        let until = ticks() + 2_000_000_000
        while ticks() < until {
            if let row = locked({ answer }) { return chromePages(row) }
            usleep(50_000)
        }
        return nil
    }

    /// Only Chrome's exit counts as an answer.
    func close() { closing = send(3, "Browser.close") ? "asked" : "noPipe" }

    /// Closing our end is what a crash of this program does to Chrome.
    func drop() { if toChrome >= 0 { Darwin.close(toChrome); toChrome = -1 } }
}

/// Which app was in front, and when: the app before launch, every activation notice, and every change a
/// regular check saw. Bundle IDs only.
private final class FrontLog {
    private var seen = [(ms: Int, app: String, pid: pid_t, how: String)]()
    private var token: NSObjectProtocol?
    private(set) var looks = 0
    private let before = NSWorkspace.shared.frontmostApplication
    var first: pid_t? { before?.processIdentifier }
    init() {
        add(before, "before")
        // A short switch can fall between two looks, so take every activation too.
        token = NSWorkspace.shared.notificationCenter.addObserver(
            forName: NSWorkspace.didActivateApplicationNotification, object: nil, queue: nil) { [weak self] note in
            self?.add(note.userInfo?[NSWorkspace.applicationUserInfoKey] as? NSRunningApplication, "activated")
        }
    }
    private func add(_ app: NSRunningApplication?, _ how: String) {
        guard seen.count < 40 else { return }
        seen.append((Int(Double(ticks() - nativeStart) / 1e6), app?.bundleIdentifier ?? "none", app?.processIdentifier ?? -1, how))
    }
    func look() {
        looks += 1
        let app = NSWorkspace.shared.frontmostApplication
        if seen.last?.pid != app?.processIdentifier ?? -1 { add(app, "seen") }
    }
    func rows(_ ours: pid_t?) -> [[String: Any]] {
        seen.map { ["ms": $0.ms, "app": $0.app, "how": $0.how, "ours": $0.pid > 0 && $0.pid == ours,
                    "first": $0.pid > 0 && $0.pid == first] }
    }
}

/// The reads of one look. An attribute an element doesn't have is an answer; every other error, and an answer of the wrong
/// kind, is a failed read and is counted.
final class ChromeLook {
    private(set) var failed = 0, first = [String]()   // the first five, for the report
    private(set) var answer = AXError.success         // what the last read answered
    var place = ""
    private let texts: Set<String> = [kAXRoleAttribute, kAXSubroleAttribute, kAXTitleAttribute, kAXDescriptionAttribute,
                                      kAXPlaceholderValueAttribute]

    func fail(_ key: String, _ why: String) {
        failed += 1
        if first.count < 5 { first.append("\(key) \(why)\(place)") }
    }

    func read(_ el: AXUIElement, _ key: String) -> AnyObject? {
        let (status, raw) = fixtureRead(el, key)
        answer = status
        switch status {
        case .success:
            if texts.contains(key) && !(raw is String) { fail(key, "wrong kind"); return nil }
            return raw as AnyObject?
        case .attributeUnsupported, .noValue:
            if key == kAXRoleAttribute { fail(key, "missing") }   // every element has one
        default: fail(key, "error \(status.rawValue)")
        }
        return nil
    }

    /// Whether what an element holds must not be read: it is a password field, or it couldn't be read whether it is one.
    func secret(_ el: AXUIElement) -> Bool {
        let before = failed
        return isSecure(el, read) || failed > before
    }

    func elements(_ el: AXUIElement, _ key: String) -> [AXUIElement] {
        guard let raw = read(el, key) else { return [] }
        guard let list = raw as? [AXUIElement] else { fail(key, "wrong kind"); return [] }
        return list
    }

    /// One element, or nil if there is none.
    func element(_ el: AXUIElement, _ key: String) -> AXUIElement? { read(el, key).map { $0 as! AXUIElement } }

    /// A text, or nil if there is none. For attributes that can also hold something else.
    func text(_ el: AXUIElement, _ key: String) -> String? {
        guard let raw = read(el, key) else { return nil }
        if let text = raw as? String ?? (raw as? URL)?.absoluteString { return text }
        fail(key, "wrong kind")
        return nil
    }
}

private final class ChromeApp: ChromeWorld {
    private static let prompters: Set<String> = ["SecurityAgent", "UserNotificationCenter", "CoreServicesUIAgent",
                                                 "universalAccessAuthWarn", "Installer Progress"]
    private let options: ChromeOptions
    private let front = ExternalFront()
    private let moves = FrontLog()
    private let opener = PageOpener()
    private var asked = false
    private var app: NSRunningApplication?
    private var mark: ProcessMark?
    private var root: AXUIElement?
    private var fields = [AXUIElement]()      // the planned ones, as last seen
    private var chosen: [AXUIElement]?        // as they were at the first write
    private var written = Set<Int>()
    private var counts = [[Int?]]()           // the last three looks at a kept window: windows, pages
    private let others: [ProcessMark]
    private(set) var nodes = [[String: Any]]()
    private(set) var info = [String: Any]()

    init(_ options: ChromeOptions) {
        self.options = options
        others = ChromeApp.instances().compactMap { ProcessMark($0.processIdentifier) }
    }

    var bound: Bool { app != nil }
    var state: [String: Any] {
        ["info": info, "nodes": nodes, "front": moves.rows(mark?.pid), "opener": opener.state, "closing": opener.closing]
    }
    func seconds() -> Double { Double(ticks() - nativeStart) / 1e9 }
    func pause() { pump(0.25) }

    // Workspace notifications need the run loop.
    private func pump(_ seconds: Double) {
        let end = Date(timeIntervalSinceNow: seconds)
        while Date() < end {
            if !RunLoop.current.run(mode: .default, before: min(end, Date(timeIntervalSinceNow: 0.05))) { usleep(20_000) }
        }
    }

    private static func instances() -> [NSRunningApplication] {
        NSRunningApplication.runningApplications(withBundleIdentifier: chromeID)
    }

    // Owner names only. Any open system question counts, also one that was there
    // before us: a new one could wait behind it. Before the launch it stops only this try.
    private func question() -> ChromeStop? {
        guard let list = CGWindowListCopyWindowInfo([.optionOnScreenOnly], kCGNullWindowID) as? [[String: Any]]
        else { return asked ? .end(.promptUnreadable) : .fail("promptUnreadable") }
        guard list.contains(where: { ChromeApp.prompters.contains($0[kCGWindowOwnerName as String] as? String ?? "") })
        else { return nil }
        return asked ? .end(.prompt) : .fail("promptOpen")
    }

    // Our profile folder is new and unique, so this argument marks the copy we started.
    private func ours(_ pid: pid_t) -> Bool {
        processArguments(pid)?.dropFirst().contains("--user-data-dir=" + options.profile) == true
    }

    func settled() -> ChromeStop? {
        watchdog.at(.check)
        pump(0.05)
        moves.look()
        if front.same() != true { return .end(.foreground) }
        return question()
    }

    func check() -> ChromeStop? {
        if let stop = settled() { return stop }
        guard valueQuiet() else { return .fail("notIdle") }
        guard seconds() < 90 else { return .fail("deadline") }
        if let mark = mark, !mark.alive { return .end(.exitedEarly) }
        return nil
    }

    /// Start Chrome ourselves: only a child can be handed a pipe. It is suspended until every check has passed, so a
    /// refusal ends a program that never ran. From SIGCONT on, `mark` is ours to quit even if macOS never lists it as an app.
    func launch() -> ChromeStop? {
        let program = chromePath + "/Contents/MacOS/Google Chrome"
        watchdog.at(.signature)
        guard let disk = verifiedHash(chromePath, chromeID, 0, team: chromeTeam) else { return .fail("chromeSignature") }
        info["others"] = others.count
        // The key is missing while the screen is unlocked.
        info["locked"] = (CGSessionCopyCurrentDictionary() as? [String: Any]).map { $0["CGSSessionScreenIsLocked"] as? Bool ?? false } ?? "unknown"
        // Children we killed that didn't end. quit() reports them too: without `mark` it has nothing else to look at.
        var left = [String]()
        defer { if !left.isEmpty { info["left"] = left } }
        watchdog.at(.control)
        if let why = controlStop(&left) { return .end(why) }
        watchdog.at(.question)
        let trust = trustStop(&left)
        info["trust"] = trust.said
        if let why = trust.why { return .end(why) }
        guard let own = Responsibility() else { return .end(.symbolMissing) }
        var a: [Int32] = [-1, -1], b: [Int32] = [-1, -1]
        guard pipe(&a) == 0, pipe(&b) == 0 else { return .fail("noPipe") }
        // All ends on 20 or above: one left on 3 or 4 would be overwritten in the child and hide a leak.
        let high = [a[0], b[1], a[1], b[0]].map { fcntl($0, F_DUPFD_CLOEXEC, 20) }
        (a + b).forEach { close($0) }
        guard high.allSatisfy({ $0 >= 20 }) else { return .fail("noPipe") }
        if let stop = check() { return stop }
        watchdog.at(.start)
        guard let pid = spawnSuspended(program, options.arguments, ends: (high[0], high[1]), own: own) else { return .end(.launchRefused) }
        // Close our copies of Chrome's two ends, or neither side would see the other one go.
        close(high[0]); close(high[1])
        func refusal() -> ChromeStop? {
            guard own.of(pid) == pid else { return .end(.notItself) }
            guard descriptorRows(pid)?.map({ $0.proc_fd }).sorted() == [0, 1, 2, 3, 4] else { return .end(.extraDescriptors) }
            // Exactly ours: the switches that prevent questions, our folder, the pipe, no port.
            guard processArguments(pid).map({ Array($0.dropFirst()) }) == options.arguments else { return .end(.wrongArguments) }
            guard verifiedHash(program, chromeID, pid, team: chromeTeam) == disk else { return .end(.identity) }
            return check()
        }
        watchdog.at(.identity)
        guard let started = ProcessMark(pid) else { discard(pid, &left); return .end(.launchUnknown) }
        if let stop = refusal() { discard(pid, &left); return stop }
        opener.attach(write: high[2], read: high[3])
        watchdog.at(.resume)
        guard watchdog.resume(pid) else { discard(pid, &left); return .end(.launchUnknown) }
        asked = true
        mark = started
        let limit = seconds() + Double(options.launch)
        while app == nil {
            watchdog.at(.appear)
            app = NSRunningApplication(processIdentifier: pid)
            if let stop = check() { return stop }
            guard seconds() < limit else { return .end(.launchUnknown) }
            pump(0.05)
        }
        guard ours(pid) else { return .end(.notOurs) }
        let element = AXUIElementCreateApplication(pid)
        guard AXUIElementSetMessagingTimeout(element, 1.0) == .success else { return .fail("axTimeout") }
        root = element
        return nil
    }

    func prepare() {
        watchdog.at(.ask)
        opener.ask(options.url)
        // Chrome builds page contents for accessibility clients only after this.
        guard !options.axSwitch, let root = root, info["enabled"] as? Bool != true else { return }
        let key = "AXEnhancedUserInterface"
        let status = AXUIElementSetAttributeValue(root, key as CFString, kCFBooleanTrue)
        // macOS can answer with an error although the value was taken (seen with -25208), so the value itself decides.
        let (read, raw) = fixtureRead(root, key)
        info["enable"] = Int(status.rawValue)
        info["enableRead"] = Int(read.rawValue)
        info["enabled"] = read == .success ? raw as? Bool == true : status == .success
    }

    private func mine(_ el: AXUIElement) -> Bool {
        var pid: pid_t = -1
        return AXUIElementGetPid(el, &pid) == .success && pid == app?.processIdentifier
    }

    private func describe(_ el: AXUIElement, _ depth: Int, _ page: Bool) -> [String: Any] {
        var row: [String: Any] = ["depth": depth, "page": page]
        for key in ["AXRole", "AXSubrole", "AXTitle", "AXDescription", "AXValue", "AXIdentifier", "AXPlaceholderValue",
                    "AXDOMIdentifier", "AXEnabled", "AXFocused", "AXMinimized"] where key != "AXValue" || !ChromeLook().secret(el) {
            let (status, raw) = fixtureRead(el, key)
            if status == .success {
                if let text = raw as? String { row[key] = String(text.prefix(120)) }
                else if let number = raw as? NSNumber { row[key] = number }
                else { row[key] = "(other type)" }
            } else if status != .attributeUnsupported && status != .noValue {
                row[key] = "(error \(status.rawValue))"
            }
        }
        return row
    }

    /// Whether the focus is in a frame. The way goes up from the focused element, so of what is in the frame only each parent is
    /// asked for, never a name or a value. That nothing has the focus is an answer; a failed read is counted and fails the look.
    private func focusInside(_ frames: [AXUIElement], page: AXUIElement?, _ root: AXUIElement, _ look: ChromeLook) -> Bool {
        look.place = ", focus"
        let before = look.failed
        let first = look.element(root, kAXFocusedUIElementAttribute)
        info["focusAnswer"] = Int(look.answer.rawValue)
        info["focusFrame"] = nil
        guard var el = first else {
            info["focus"] = look.failed > before ? "unread" : "nothing"
            return false
        }
        for _ in 0..<2 * WEB_DEPTH {
            if let at = frames.firstIndex(where: { CFEqual($0, el) }) { (info["focus"], info["focusFrame"]) = ("frame", at); return true }
            if let page = page, CFEqual(page, el) { info["focus"] = "page"; return false }
            if CFEqual(root, el) { info["focus"] = "outside"; return false }
            guard let up = look.element(el, kAXParentAttribute) else {
                info["focus"] = look.failed > before ? "unread" : "outside"
                return false
            }
            el = up
        }
        look.fail(kAXParentAttribute, "without end")
        info["focus"] = "unread"
        return false
    }

    /// Where an element is, for the record, or what the two reads answered if that isn't known.
    private func numbers(_ el: AXUIElement) -> Any {
        if let box = elementBox(el) { return [box.minX, box.minY, box.width, box.height].map { Int($0) } }
        return [kAXPositionAttribute, kAXSizeAttribute].map { "\($0) \(fixtureRead(el, $0).0.rawValue)" }
    }

    /// All that the record says about a frame: whose it is, where, and what lies around it. Not its title, which is the frame's own.
    private func outline(_ el: AXUIElement, _ at: String, _ depth: Int, _ above: [AXUIElement]) -> [String: Any] {
        let parts = URLComponents(string: at)
        let word = chromeFrameHost(at) == "unknown" ? String((parts?.scheme ?? "").prefix(24)) + ":" : (parts?.scheme ?? "") + "://" + chromeFrameHost(at)
        return ["AXRole": "AXWebArea", "depth": depth, "page": true, "frame": true, "url": at == options.url ? "ours" : word, "box": numbers(el),
                "above": above.reversed().map { ["role": str($0, kAXRoleAttribute) ?? "unknown", "box": numbers($0)] as [String: Any] }]
    }

    func view(record: Bool) -> ChromeView {
        watchdog.at(.look)
        var out = ChromeView(options.site)
        guard let root = root else { return out }
        let look = ChromeLook()
        defer {
            // The record's own look is newer than the try's last one, so its failed reads stand apart.
            info[record ? "unreadAtEnd" : "unread"] = look.first
            if !record && look.failed > 0 { info["unreadLooks"] = (info["unreadLooks"] as? Int ?? 0) + 1 }
        }
        let windows = look.elements(root, kAXWindowsAttribute)
        out.windows = windows.count
        out.unread = look.failed
        if record {
            nodes = []
            let shown = layer0Windows(pid: app!.processIdentifier)
            info["shown"] = shown.count
            // The size it really got: macOS may give a window less than we asked for.
            info["frames"] = shown.map { $0[kCGWindowBounds as String] as? [String: Double] ?? [:] }
        }
        var hits = [(el: AXUIElement, role: String)](), secure = false, frame = false
        var frames = [AXUIElement](), places = [[Int]](), buttons = [[Int]](), own: AXUIElement?
        // Of each: whether it is in our page, its way down the tree, and the three elements above it.
        typealias Spot = (el: AXUIElement, page: Bool, place: [Int], above: [AXUIElement])
        var level = windows.enumerated().map { Spot($1, false, [$0], []) }
        var depth = 0, seen = 0, cut = false
        while !level.isEmpty && depth < WEB_DEPTH {
            var next = [Spot]()
            for (el, page, place, above) in level {
                guard seen < (options.site.planned ? 4000 : 1500), seconds() < 100 else {
                    cut = true
                    level = []
                    next = []
                    break
                }
                seen += 1
                guard mine(el) else { out.stop = .end(.otherProcess); return out }
                look.place = ", depth \(depth)" + (page ? ", page" : "")
                let role = look.read(el, kAXRoleAttribute) as? String
                var inside = page
                if role == "AXWebArea" && page {
                    // A frame, also with our page's own address. It may hold anything, so its children are never even listed.
                    let at = look.text(el, "AXURL") ?? "", box = elementBox(el)
                    if record { nodes.append(outline(el, at, depth, above)) }
                    guard options.site.planned || at == options.url || at.isEmpty || at.hasPrefix("about:") || at.hasPrefix("chrome://")
                            || at.hasPrefix("chrome-untrusted://") else { out.stop = .end(.otherPage); return out }
                    frame = true
                    frames.append(el)
                    out.frames.append(ChromeFrame(host: chromeFrameHost(at), box: box, around: above.last.flatMap(elementBox), place: place))
                    continue
                }
                if record { nodes.append(describe(el, depth, page)) }
                if role == "AXWebArea" {
                    let at = look.text(el, "AXURL") ?? ""
                    if record { nodes[nodes.count - 1]["url"] = at == options.url ? "ours" : String(at.prefix(24)) }
                    if at == options.url {
                        out.ours += 1
                        own = el
                        inside = true
                    } else {
                        // Chrome's own surfaces and a page not loaded yet. Never read inside them.
                        guard at.isEmpty || at.hasPrefix("about:") || at.hasPrefix("chrome://")
                                || at.hasPrefix("chrome-untrusted://") else { out.stop = .end(.otherPage); return out }
                        continue
                    }
                }
                if page {
                    if isSecure(el, look.read) { secure = true }
                    if let role = role, chromeRoles.contains(role) { hits.append((el, role)); places.append(place) }
                    if role == "AXButton" { buttons.append(place) }
                    if role == "AXStaticText", let text = look.text(el, kAXValueAttribute) { out.texts.append(text) }
                }
                next += look.elements(el, kAXChildrenAttribute).enumerated().map { Spot($1, inside, place + [$0], above.suffix(2) + [el]) }
            }
            level = next
            depth += 1
        }
        // An unread part could hold another page or field. One password field, shown or not, refuses the whole form, but not a plan's:
        // there it counts as one we leave alone, and what it holds is never read.
        if cut || !level.isEmpty { out.stop = .fail("treeCut") }
        else if secure && !options.site.planned { out.stop = .fail("passwordField") }
        else if frame && !options.site.planned { out.stop = .fail("unreadFrame") }
        else if frame && focusInside(frames, page: own, root, look) { out.stop = .fail("frameFocus") }
        out.incomplete = chromeIncomplete(out.frames.map { $0.place }, places, buttons)
        look.place = ", control"
        // `usable` is about yes or no: a failed read there is a no and refuses the field.
        var holds = [String?]()
        let controls = hits.map { el, role -> ChromeControl in
            // Chrome calls a checkbox's value settable but ignores the setting, so only its press counts.
            let box = role == "AXCheckBox", hidden = look.secret(el), raw = hidden ? nil : look.read(el, kAXValueAttribute)
            holds.append(hidden ? "password" : chromeSeen(role, raw))
            return ChromeControl(role: role, labels: labelSources(el, look.read).values.sorted(),
                          value: box ? chromeState(raw) : (raw as? String).map(normalizeReadBack),
                          usable: (box ? plainBox(el) && pressable(el) : valueSettable(el)) && !hidden && (options.site.planned || isVisible(el))
                              && (attr(el, kAXEnabledAttribute) as? Bool) == true, shown: isVisible(el))
        }
        out.unread = look.failed
        let match = chromeFind(controls, options.site.fields)
        (out.why, out.at) = (match.why, match.at)
        out.found = match.found.map { controls[$0] }
        out.others = controls.indices.filter { !match.found.contains($0) }.map {
            ChromeControl(role: controls[$0].role, labels: controls[$0].labels, value: holds[$0])
        }
        fields = match.found.map { hits[$0].el }
        if frame { out.spots = fields.map(elementBox) }
        out.same = chosen.map { $0.count == fields.count && zip($0, fields).allSatisfy { CFEqual($0, $1) } } ?? true
        if record {
            info["texts"] = out.texts.map { String($0.prefix(200)) }
            // What the rule says of each planned field, by each of a frame's two boxes, so that a stop can be checked against the page.
            if frame {
                info["covers"] = zip(options.site.fields, out.spots).map { field, spot -> [String: Any] in
                    ["label": field.label, "stops": out.frames.contains { $0.covers(spot) },
                     "frames": out.frames.prefix(20).map { ["box": ChromeFrame.over($0.box, spot), "around": ChromeFrame.over($0.around, spot)] }]
                }
            }
            // Read only: what each control would let us do, also the drop-down we leave alone.
            info["controls"] = hits.map { el, role -> [String: Any] in
                var names: CFArray?
                let status = AXUIElementCopyActionNames(el, &names)
                return ["role": role, "labels": labelSources(el), "settable": valueSettable(el), "secure": ChromeLook().secret(el),
                        "visible": isVisible(el), "actions": names as? [String] ?? ["(error \(status.rawValue))"]]
                    .merging(frame ? ["box": numbers(el)] : [:]) { a, _ in a }
            }
        }
        return out
    }

    /// Scroll to a planned field that is still the one we saw. This changes no value; whether it worked, the next looks say.
    func show(_ i: Int) -> Bool {
        guard options.fill, options.site.planned, fields.indices.contains(i), !written.contains(i), mine(fields[i]) else { return false }
        if chosen == nil { chosen = fields }
        watchdog.at(.write)
        let status = AXUIElementPerformAction(fields[i], "AXScrollToVisible" as CFString)
        info["scrolls"] = (info["scrolls"] as? [Int] ?? []) + [Int(status.rawValue)]
        return status == .success
    }

    /// Switches and toggle buttons call themselves checkboxes too, and pressing a button can send a form. Only their subrole
    /// tells them apart, so it must have been read, and there must be none.
    private func plainBox(_ el: AXUIElement) -> Bool {
        let subrole = fixtureRead(el, kAXSubroleAttribute).0
        return subrole == .attributeUnsupported || subrole == .noValue
    }

    private func pressable(_ el: AXUIElement) -> Bool {
        var names: CFArray?
        return AXUIElementCopyActionNames(el, &names) == .success && (names as? [String])?.contains(kAXPressAction) == true
    }

    /// The only press in the Chrome part: a planned checkbox that is still the one we chose. All it must be is read again here,
    /// because the last look is a little older. A press toggles, so `write` never lets it happen twice. nil: nothing was pressed.
    private func press(_ i: Int) -> AXError? {
        let el = fields[i]
        guard options.fill, options.site.fields[i].box, mine(el), let chosen = chosen, chosen.indices.contains(i), CFEqual(chosen[i], el),
              attr(el, kAXRoleAttribute) as? String == "AXCheckBox", plainBox(el),
              attr(el, kAXEnabledAttribute) as? Bool == true, pressable(el),
              chromeState(attr(el, kAXValueAttribute)) == "" else { return nil }
        info["press"] = "pressed"   // before the call: Chrome can answer no although it sent the click
        return AXUIElementPerformAction(el, kAXPressAction as CFString)
    }

    func write(_ i: Int) -> Bool {
        guard options.fill, fields.indices.contains(i), !written.contains(i), mine(fields[i]) else { return false }
        if chosen == nil { chosen = fields }
        written.insert(i)
        watchdog.at(.write)
        watchdog.writing(i)
        if options.site.fields[i].box {
            // Chrome changes the state it reports before the page has answered. The looks after this need our page's own line as well,
            // or, on a site that has none, the same state a second later.
            info["press"] = "notPressed"
            let status = press(i)
            if let status = status { info["pressAnswer"] = Int(status.rawValue) }
            return status == .success
        }
        let status = AXUIElementSetAttributeValue(fields[i], kAXValueAttribute as CFString, options.site.fields[i].text as CFString)
        info["writes"] = (info["writes"] as? [Int] ?? []) + [Int(status.rawValue)]
        return status == .success
    }

    private func descendants(_ pid: pid_t) -> [ProcessMark] {
        var pids = [pid_t](repeating: 0, count: 512)
        let count = proc_listchildpids(pid, &pids, Int32(pids.count * MemoryLayout<pid_t>.size))
        return pids.prefix(max(0, Int(count))).compactMap { ProcessMark($0) }
    }

    /// Our Chrome, its child processes, and those that detached from it (the crash handler's parent is launchd). Those run a
    /// program inside Chrome's bundle and name our profile folder; no other program's arguments are read.
    private func family() -> [ProcessMark] {
        guard let mark = mark else { return [] }
        var out = [mark] + descendants(mark.pid)
        var pids = [pid_t](repeating: 0, count: 16384), name = [CChar](repeating: 0, count: 4096)
        let size = proc_listpids(UInt32(PROC_UID_ONLY), getuid(), &pids, Int32(pids.count * MemoryLayout<pid_t>.size))
        for pid in pids.prefix(max(0, Int(size)) / MemoryLayout<pid_t>.size) where pid > 1 {
            guard proc_pidpath(pid, &name, 4096) > 0, String(cString: name).hasPrefix(chromePath + "/"),
                  let row = ProcessMark(pid), !out.contains(row),
                  processArguments(pid)?.contains(where: { $0.hasSuffix(options.profile) || $0.contains(options.profile + "/") }) == true
            else { continue }
            out.append(row)
        }
        return out
    }

    func audit() -> ChromeStop? {
        watchdog.at(.audit)
        guard mark?.alive == true else { return nil }   // quit() reports that
        let all = family(), open = listeners(all)
        info["family"] = all.count
        info["listeners"] = open ?? -1
        return open == 0 ? nil : .end(open == nil ? .listenersUnknown : .listener)
    }

    /// Browser.close, then closing the pipe, then one SIGTERM. Only the first is a clean end; never SIGKILL.
    func quit() -> [ChromeStop] {
        watchdog.at(.quit)
        guard let mark = mark else { return info["left"] == nil ? [] : [.end(.childrenLeft)] }
        var left = [ChromeStop]()
        func within(_ limit: Double, _ done: () -> Bool) -> Bool {   // by the clock: pump(0.1) takes about 0.2 s
            let until = seconds() + limit
            while !done() && seconds() < until { pump(0.1) }
            return done()
        }
        var helpers = family().filter { $0 != mark }
        info["children"] = helpers.count
        // Listed until it ends: its updater runs outside Chrome's bundle without naming our profile, so nobody finds it later.
        func ended() -> Bool {
            helpers += descendants(mark.pid).filter { !helpers.contains($0) }
            return !mark.alive
        }
        // Once it is dead its children can't be listed, so they may still run.
        if !mark.alive { left.append(.end(.exitedEarly)) } else {
            opener.close()
            if opener.closing == "asked", within(10, ended) { info["quitBy"] = "browserClose" } else {
                left.append(.end(.quitForced))
                opener.drop()
                if within(10, ended) { info["quitBy"] = "pipeClosed" }
                // Same pid and start time as at launch, still with our own profile folder in its arguments.
                else if ours(mark.pid), mark.alive, kill(mark.pid, SIGTERM) == 0, within(5, ended) { info["quitBy"] = "signal" }
            }
            if mark.alive { left.insert(.end(.notQuit), at: 0) }
        }
        var status: Int32 = 0
        if waitpid(mark.pid, &status, WNOHANG) == mark.pid { info["status"] = Int(status) }
        // Listed again as well: one may have started after the first list. After about 20 s Chrome starts its updater, which was
        // seen to outlive it by 6 s. One that stays longer than this is still a failure, and the report names it.
        let since = seconds()
        var names = [String]()
        func gone() -> Bool {
            let late = family().filter { $0 != mark && !helpers.contains($0) }
            let staying = (helpers + late).filter { $0.alive }
            names = staying.prefix(10).map { "\($0.program) pid \($0.pid) started \($0.seconds)" }   // seconds since 1970
            return staying.isEmpty
        }
        // The names come from the look that decides: a second one could find the process gone and name nothing.
        if !within(20, gone) {
            left.append(.end(.childrenLeft))
            info["left"] = names
        }
        info["childrenMs"] = Int((seconds() - since) * 1000)
        return left
    }

    /// What is left of this try once a person has the window.
    func kept() -> ChromeKept { ChromeLeft(alive: { self.mark?.alive == true }, count: { self.openWindows() }, end: { self.leave() }) }

    /// Two answers must agree that there is none. Chrome's own count has every tab, minimized or on another desktop, which
    /// Accessibility leaves out; Accessibility also sees a window that shows no page. macOS's window list is no help: it goes on
    /// listing a closed window, off the screen, exactly like a minimized one.
    private func openWindows() -> Int? {
        guard let root = root else { return nil }
        let (status, raw) = fixtureRead(root, kAXWindowsAttribute)
        let seen = status == .success ? (raw as? [AXUIElement])?.count : nil, pages = seen == nil ? nil : opener.pages()
        counts = counts.suffix(2) + [[seen, pages]]
        guard let windows = seen, let tabs = pages else { return nil }
        return max(windows, tabs)
    }

    /// Why Chrome is closed, as a file beside its profile, because nobody reads this program's output any more: whether it still ran,
    /// and the last three looks, each with Accessibility's windows and Chrome's pages. null: no answer, or not asked.
    private func reason() {
        let looks = counts.map { $0.map { $0.map { $0 as Any } ?? NSNull() } }
        let row: [String: Any] = ["schema": "closed1", "at": Int(Date().timeIntervalSince1970), "running": mark?.alive == true, "looks": looks]
        guard let data = try? JSONSerialization.data(withJSONObject: row, options: [.sortedKeys]) else { return }
        let file = Darwin.open(options.profile + "-closed.json", O_WRONLY | O_CREAT | O_EXCL | O_NOFOLLOW | O_CLOEXEC, 0o600)
        guard file >= 0 else { return }
        _ = data.withUnsafeBytes { Darwin.write(file, $0.baseAddress, data.count) }
        Darwin.close(file)
    }

    /// Chrome has no window or is gone. Its profile holds what the person's visit left, so it goes too, but only when nothing uses it.
    private func leave() {
        reason()
        guard quit().allSatisfy({ $0 == .end(.exitedEarly) }), mark?.alive != true else { return }
        try? FileManager.default.removeItem(atPath: options.profile)
    }

    func untouched() -> ChromeStop? {
        watchdog.at(.after)
        if mark != nil { pump(1) }   // one that goes because of ours may take a moment longer
        return others.allSatisfy { $0.alive } ? nil : .end(.othersChanged)
    }
}

private final class ChromeLeft: ChromeKept {
    private let isAlive: () -> Bool, count: () -> Int?, end: () -> Void
    init(alive: @escaping () -> Bool, count: @escaping () -> Int?, end: @escaping () -> Void) { (isAlive, self.count, self.end) = (alive, count, end) }
    func alive() -> Bool { isAlive() }
    func windows() -> Int? { count() }
    func rest() { usleep(2_000_000) }
    func close() { end() }
}

func runChrome(_ arguments: [String]) -> Never {
    guard let options = ChromeOptions(arguments, profileOK: chromeProfile) else { refuse(.usage, "bad_arguments") }
    watchdog.at(.permission)
    requireTrust()
    let app = ChromeApp(options)
    let r = chromeTry(options, app)
    var row: [String: Any] = ["schema": "chrome3", "mode": options.fill ? "fill" : "probe", "site": options.site.name, "stage": r.stage,
        "setter": r.setter, "bound": r.bound, "quit": r.quit, "done": r.done, "marks": r.marks].merging(app.state) { a, _ in a }
    row["fields"] = zip(options.site.fields, r.fields).map { ["label": $0.label, "state": $1] }
    if let why = r.failure { row["failure"] = why }
    if let at = r.at { row["at"] = options.site.fields[at].label }
    if let name = r.other { row["other"] = name }
    if let why = r.end { row["end"] = why.rawValue }
    if options.site.planned {
        row["kept"] = r.kept
        row.merge(r.embedded) { a, _ in a }
    }
    watchdog.at(.report)
    guard r.kept else { emit(r.done ? .ok : .failed, row) }
    // The worker reads this line and goes; from here on this program only waits for the person.
    let kept = app.kept()
    watchdog.rest()   // before the report: once that says "kept", nothing here may end Chrome any more
    tell(r.done ? .ok : .failed, row)
    chromeKeep(kept)
    exit(0)
}

// MARK: main
let args = Array(CommandLine.arguments.dropFirst())

guard let command = args.first else { refuse(.usage, "no_command") }
switch command {
case "--passive18":
    guard args.count == 3 else { refuse(.usage, "bad_arguments") }
    guard parentVerified() else { refuse(.refused, "parent_identity") }
    runViewer(args[1], args[2])
case "--chrome-try":
    // First of all: asking who started us can get stuck as well.
    watchdog.start(args.dropFirst().first.map { ["probe", "fill"].contains($0) ? $0 : "unknown" } ?? "unknown")
    guard parentVerified() else { refuse(.refused, "parent_identity") }
    runChrome(Array(args.dropFirst()))
case "--fill", "--type": refuse(.refused, "typing_disabled")
case "--fixture-click", "--fixture-fill":
    guard args.count == 2 else { refuse(.usage, "bad_arguments") }
    fixtureStep(args[1], command == "--fixture-click")
case "--capture-display":
    guard args.count == 3 && args[1] == "--out" else { refuse(.usage, "bad_arguments") }
    capture(nil, args[2])
case "--preflight":
    if args.count != 1 {
        guard args == ["--preflight", "--passive18"], parentVerified() else { refuse(.refused, "parent_identity") }
    }
    preflight()
case "--selftest": selftest()
default:
    guard args.count >= 2, policyFor(args[1]) != nil else { refuse(.usage, "app_not_allowed") }
    let bundle = args[1]
    let forms = isForms(bundle)
    switch command {
    case "--open" where args.count == 2 && !forms: openApp(bundle)
    case "--read" where args.count == 2 && !forms: read(bundle)
    case "--dump" where args.count == 2 && !forms: dump(bundle)
    case "--press" where args.count == 4 && args[2] == "--label" && !forms: press(bundle, args[3])
    case "--capture" where args.count == 4 && args[2] == "--out": capture(bundle, args[3])
    case "--fields" where args.count == 2 && forms: fields(bundle)
    default: refuse(.usage, "bad_arguments")
    }
}
