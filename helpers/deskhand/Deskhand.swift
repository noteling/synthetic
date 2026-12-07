// Deskhand: the one process that holds Accessibility and Screen Recording for employee app actions (slice B,
// docs/deskhand.md). Launched only through LaunchServices by synthetics/deskhand.py
// (`open -n -g -W -a Deskhand.app -o OUT --stderr ERR --args ...`), so TCC attributes it to Deskhand.app and never
// to the worker's Python. Every command prints exactly one JSON line and exits; 0 means every check held.
//
// The allow-list below is a second fence: the engine checks the same rules first. Never free-form coordinates,
// never a full-screen or display capture, never Return in Calculator.
import AppKit
import ApplicationServices
import CoreGraphics
import CryptoKit
import Foundation

// MARK: policy (mirrors synthetics/deskhand.py APPS)

struct Policy {
    let labels: Set<String>
    let typeChars: Set<Character>
    let typeMax: Int
}

let POLICIES: [String: Policy] = [
    "com.apple.calculator": Policy(
        labels: ["0", "1", "2", "3", "4", "5", "6", "7", "8", "9", "All Clear", "Clear", "AC", "C"],
        typeChars: Set("0123456789.+-*/=%"), typeMax: 16),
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

func emit(_ code: Exit, _ fields: [String: Any] = [:]) -> Never {
    var out = fields
    out["exit"] = Int(code.rawValue)
    let data = (try? JSONSerialization.data(withJSONObject: out, options: [.sortedKeys])) ?? Data("{\"exit\":6}".utf8)
    FileHandle.standardOutput.write(data)
    FileHandle.standardOutput.write(Data("\n".utf8))
    exit(code.rawValue)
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
    emit(.ok, ["accessibility": AXIsProcessTrusted(), "screen_recording": CGPreflightScreenCaptureAccess(),
               "post_event": CGPreflightPostEventAccess()])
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

func capture(_ bundle: String, _ out: String) -> Never {
    guard outAllowed(out) else { refuse(.usage, "out_not_allowed") }
    if !CGPreflightScreenCaptureAccess() { refuse(.noPermission, "no_screen_recording") }
    let app = runningApp(bundle)
    let windows = layer0Windows(pid: app.processIdentifier)
    if windows.count != 1 { refuse(.refused, "window_not_unique", ["windows": windows.count]) }
    guard let number = windows[0][kCGWindowNumber as String] as? Int else { refuse(.failed, "no_window_number") }
    let task = Process()
    task.executableURL = URL(fileURLWithPath: "/usr/sbin/screencapture")
    task.arguments = ["-x", "-o", "-t", "png", "-l", String(number), out]
    task.standardInput = FileHandle.nullDevice
    task.standardOutput = FileHandle.nullDevice
    task.standardError = FileHandle.nullDevice
    do { try task.run() } catch { refuse(.failed, "capture_failed") }
    task.waitUntilExit()
    var st = stat()
    guard task.terminationStatus == 0, lstat(out, &st) == 0, (st.st_mode & S_IFMT) == S_IFREG,
          let data = FileManager.default.contents(atPath: out), let size = pngSize(data) else {
        refuse(.failed, "capture_failed")
    }
    let sha = SHA256.hash(data: data).map { String(format: "%02x", $0) }.joined()
    emit(.ok, ["path": out, "sha256": sha, "width": size.0, "height": size.1, "window_id": number,
               "pid": Int(app.processIdentifier)])
}

// MARK: self-test (no AX, no events, no screen): the build script runs it

func selftest() -> Never {
    var checks = 0
    func expect(_ ok: Bool, _ what: String) {
        checks += 1
        if !ok { refuse(.failed, "selftest_failed", ["check": what]) }
    }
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
    expect(!outAllowed("shots/a.png") && !outAllowed("/tmp/a.jpg") && !outAllowed("/tmp/../tmp/a.png"), "out rules")
    expect(!outAllowed("/nonexistent-folder-deskhand/a.png"), "out folder must exist")
    expect(normalizeDisplay("\u{200E}1,234\u{200F}") == "1234" && normalizeDisplay("\u{2212}7") == "-7", "normalize")
    expect(looksNumeric("42") && looksNumeric("\u{2212}3.5") && !looksNumeric("Clear") && !looksNumeric(""),
           "numeric")
    let png = Data([0x89, 0x50, 0x4E, 0x47, 0x0D, 0x0A, 0x1A, 0x0A, 0, 0, 0, 13, 0x49, 0x48, 0x44, 0x52,
                    0, 0, 0, 230, 0, 0, 1, 152])
    expect(pngSize(png).map { $0 == (230, 408) } ?? false, "png size")
    expect(pngSize(Data("GIF89a".utf8)) == nil, "not png")
    emit(.ok, ["selftest": "ok", "checks": checks])
}

// MARK: main

let args = Array(CommandLine.arguments.dropFirst())

guard let command = args.first else { refuse(.usage, "no_command") }
switch command {
case "--preflight": preflight()
case "--selftest": selftest()
default:
    guard args.count >= 2, policyFor(args[1]) != nil else { refuse(.usage, "app_not_allowed") }
    let bundle = args[1]
    switch command {
    case "--open" where args.count == 2: openApp(bundle)
    case "--read" where args.count == 2: read(bundle)
    case "--dump" where args.count == 2: dump(bundle)
    case "--press" where args.count == 4 && args[2] == "--label": press(bundle, args[3])
    case "--type" where args.count == 4 && args[2] == "--text": type(bundle, args[3])
    case "--capture" where args.count == 4 && args[2] == "--out": capture(bundle, args[3])
    default: refuse(.usage, "bad_arguments")
    }
}
