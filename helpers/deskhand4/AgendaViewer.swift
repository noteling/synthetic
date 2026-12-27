import AppKit
import PDFKit
import CryptoKit
import Security

private let agendaBytes = Data(base64Encoded: "JVBERi0xLjQKMSAwIG9iago8PCAvVHlwZSAvQ2F0YWxvZyAvUGFnZXMgMiAwIFIgPj4KZW5kb2JqCjIgMCBvYmoKPDwgL1R5cGUgL1BhZ2VzIC9LaWRzIFszIDAgUl0gL0NvdW50IDEgPj4KZW5kb2JqCjMgMCBvYmoKPDwgL1R5cGUgL1BhZ2UgL1BhcmVudCAyIDAgUiAvTWVkaWFCb3ggWzAgMCA2MTIgNzkyXSAvUmVzb3VyY2VzIDw8IC9Gb250IDw8IC9GMSA0IDAgUiA+PiA+PiAvQ29udGVudHMgNSAwIFIgPj4KZW5kb2JqCjQgMCBvYmoKPDwgL1R5cGUgL0ZvbnQgL1N1YnR5cGUgL1R5cGUxIC9CYXNlRm9udCAvSGVsdmV0aWNhID4+CmVuZG9iago1IDAgb2JqCjw8IC9MZW5ndGggODkgPj4Kc3RyZWFtCkJUIC9GMSAxOCBUZiA3MiA2ODAgVGQgKE1hcGxlIDE2OjAwIFVUQyBST09NOSkgVGogMCAtNDAgVGQgKENlZGFyIDE0OjMwIFVUQyBST09NNykgVGogRVQKZW5kc3RyZWFtCmVuZG9iagp4cmVmCjAgNgowMDAwMDAwMDAwIDY1NTM1IGYgCjAwMDAwMDAwMDkgMDAwMDAgbiAKMDAwMDAwMDA1OCAwMDAwMCBuIAowMDAwMDAwMTE1IDAwMDAwIG4gCjAwMDAwMDAyNDEgMDAwMDAgbiAKMDAwMDAwMDMxMSAwMDAwMCBuIAp0cmFpbGVyCjw8IC9TaXplIDYgL1Jvb3QgMSAwIFIgPj4Kc3RhcnR4cmVmCjQ0OQolJUVPRgo=")!
private let agendaDigest = "b1b99acb20236747b6efc086d5eef80b5aba28f806715bb3f95247b51a25fc23"

func loadAgenda(_ data: Data = agendaBytes) -> [String]? {
    guard SHA256.hash(data: data).map({ String(format: "%02x", $0) }).joined() == agendaDigest,
          let pdf = PDFDocument(data: data), pdf.pageCount == 1,
          let text = pdf.page(at: 0)?.string else { return nil }
    let lines = text.split(whereSeparator: { $0.isNewline }).map(String.init)
    return lines.count == 2 ? lines : nil
}

func matches(_ lines: [String], _ query: String) -> [String] {
    query.isEmpty ? [] : lines.filter { $0.contains(query) }
}

func challenge(_ data: Data) -> String? {
    guard data.count == 36, let token = String(data: data, encoding: .ascii),
          UUID(uuidString: token)?.uuidString == token else { return nil }
    return token
}

// Every exit site has its own status, listed in docs/deskhand.md. Never reuse one.
// BEGIN lifetime
// No traffic allowed. Only a nonblocking empty pipe with a writer is live.
func lifetimeOpen(_ fd: Int32) -> Bool {
    var s = stat()
    let flags = fcntl(fd, F_GETFL)
    guard flags >= 0, flags & O_NONBLOCK != 0, flags & O_ACCMODE == O_RDONLY,
          fstat(fd, &s) == 0, s.st_mode & S_IFMT == S_IFIFO else { return false }
    var byte: UInt8 = 0
    return read(fd, &byte, 1) == -1 && errno == EAGAIN
}

// Independent of AppKit and the challenge read. No callback or close receipt
// on failure. Parent policy has a shorter 15s budget.
func watchLifetime(_ fd: Int32, seconds: UInt64) {
    let start = DispatchTime.now().uptimeNanoseconds
    Thread.detachNewThread {
        while DispatchTime.now().uptimeNanoseconds - start < seconds * 1_000_000_000 {
            guard lifetimeOpen(fd) else { _exit(11) }
            usleep(50_000)
        }
        _exit(10)
    }
}
// END lifetime

final class PassiveActions {
    private enum Step { case blank, assigned, pressed, closed, failed }
    private var step = Step.blank
    var clean: Bool { step == .closed }

    func sample(active: Bool, key: Bool, main: Bool, editing: Bool) -> Bool {
        if active || key || main || editing { step = .failed }
        return step != .failed
    }

    func assign(_ value: String?) -> Bool {
        step = step == .blank && value == "Cedar" ? .assigned : .failed
        return step == .assigned
    }

    func press() -> Bool {
        step = step == .assigned ? .pressed : .failed
        return step == .pressed
    }

    func receipt() -> Bool {
        step = step == .pressed ? .closed : .failed
        return clean
    }
}

// BEGIN GUI
private let home = "/Users/david/projects/synthetics/.synthetics/management/screen-guard/deskhand/Deskhand.app/Contents"
private func trustedParent(_ pid: pid_t) -> Bool {
    var path = [CChar](repeating: 0, count: 4096)
    var code: SecCode?
    var req: SecRequirement?
    let rule = #"anchor apple generic and identifier "local.synthetics.deskhand4" and certificate leaf[subject.OU] = "99DTFK53X4" and certificate leaf[field.1.2.840.113635.100.6.1.13] exists and certificate 1[field.1.2.840.113635.100.6.2.6] exists"#
    return pid > 1 && pid == getppid() &&
        proc_pidpath(pid, &path, 4096) > 0 && String(cString: path) == home + "/MacOS/Deskhand" &&
        SecCodeCopyGuestWithAttributes(nil, [kSecGuestAttributePid: pid] as CFDictionary, [], &code) == errSecSuccess &&
        code != nil && SecRequirementCreateWithString(rule as CFString, [], &req) == errSecSuccess &&
        req != nil && SecCodeCheckValidity(code!, [], req) == errSecSuccess && getppid() == pid
}

private func pipeFD(_ fd: Int32) -> Bool {
    var s = stat()
    return fstat(fd, &s) == 0 && s.st_mode & S_IFMT == S_IFIFO
}

private final class LocalEditor: NSTextView {
    override var readablePasteboardTypes: [NSPasteboard.PasteboardType] { [] }
    override var writablePasteboardTypes: [NSPasteboard.PasteboardType] { [] }
}

private final class PassiveWindow: NSWindow {
    override var canBecomeKey: Bool { false }
    override var canBecomeMain: Bool { false }
}

private final class Query: NSSearchField {
    override var acceptsFirstResponder: Bool { false }
    var assign: ((String?) -> Void)?
    override func setAccessibilityValue(_ value: Any?) {
        guard let assign = assign else { _exit(28) }
        assign(value as? String)
    }
}

private final class Close: NSButton {
    var press: (() -> Bool)?
    override func accessibilityPerformPress() -> Bool { press?() ?? false }
}

private final class Viewer: NSObject, NSWindowDelegate {
    let token: String
    let lines: [String]
    let window = PassiveWindow(contentRect: NSRect(x: 0, y: 0, width: 410, height: 250),
                          styleMask: [.titled], backing: .buffered, defer: false)
    let field = Query(frame: NSRect(x: 20, y: 126, width: 370, height: 26))
    let close = Close(frame: NSRect(x: 318, y: 96, width: 70, height: 26))
    let actions = PassiveActions()
    let editor = LocalEditor()
    var previous = ""
    var results: NSView?

    init(_ lines: [String], _ token: String) {
        self.lines = lines
        self.token = token
        super.init()
        window.delegate = self
        window.title = "Deskhand Agenda"
        window.setAccessibilityIdentifier(token)
        window.isRestorable = false
        window.isReleasedWhenClosed = false
        window.tabbingMode = .disallowed
        let body = window.contentView!
        for (i, line) in lines.enumerated() {
            label(body, line, "body-\(i)", 206 - i * 26)
        }
        editor.isFieldEditor = true
        editor.isRichText = false
        field.recentsAutosaveName = nil
        field.maximumRecents = 0
        field.searchMenuTemplate = nil
        field.setAccessibilityIdentifier("query")
        body.addSubview(field)
        close.title = "Close"
        close.setAccessibilityIdentifier("agenda-close")
        body.addSubview(close)
        field.assign = { [weak self] value in
            guard let s = self, s.passive(), s.field.stringValue.isEmpty,
                  s.actions.assign(value), let query = value else { _exit(29) }
            s.field.stringValue = query
            s.refresh()
            guard s.passive() else { _exit(30) }
        }
        close.press = { [weak self] in
            guard let s = self, s.passive(), s.field.stringValue == "Cedar",
                  s.results != nil, s.actions.press() else { _exit(31) }
            s.window.close()
            guard s.actions.clean, s.passive() else { _exit(32) }
            return true
        }
        window.ignoresMouseEvents = true
        window.center()
        for view in [body, field, editor, close] { view.unregisterDraggedTypes() }
        window.order(.below, relativeTo: 0)
        guard passive() else { _exit(27) }
    }

    func passive() -> Bool {
        actions.sample(active: NSApp.isActive, key: window.isKeyWindow,
                       main: window.isMainWindow, editing: field.currentEditor() != nil)
    }

    func windowWillReturnFieldEditor(_ sender: NSWindow, to client: Any?) -> Any? {
        client as? NSSearchField === field ? editor : nil
    }

    func label(_ parent: NSView, _ line: String, _ id: String, _ y: Int) {
        let text = NSTextField(labelWithString: line)
        text.frame = NSRect(x: 20, y: y, width: 370, height: 22)
        text.setAccessibilityIdentifier(id)
        parent.addSubview(text)
    }

    func refresh() {
        let query = field.stringValue
        guard query != previous else { return }
        previous = query
        results?.removeFromSuperview()
        results = nil
        let hits = matches(lines, query)
        guard !hits.isEmpty else { return }
        let group = NSView(frame: NSRect(x: 0, y: 10, width: 410, height: 82))
        group.setAccessibilityElement(true)
        group.setAccessibilityRole(.group)
        group.setAccessibilityIdentifier("results")
        group.setAccessibilityLabel("Search Results")
        label(group, "Search Results", "heading", 56)
        for (i, line) in hits.enumerated() { label(group, line, "hit-\(i)", 30 - i * 26) }
        window.contentView!.addSubview(group)
        results = group
    }

    func windowWillClose(_ notification: Notification) {
        guard notification.object as? NSWindow === window, passive(), actions.receipt() else { _exit(33) }
        let receipt = "pass18:" + token
        guard Darwin.write(STDOUT_FILENO, receipt, receipt.utf8.count) == receipt.utf8.count else { _exit(34) }
        DispatchQueue.main.async {
            guard self.actions.clean, self.passive() else { _exit(35) }
            NSApp.terminate(nil)
        }
    }
}

private final class NoRestore: NSObject, NSApplicationDelegate {
    func applicationShouldSaveApplicationState(_ app: NSApplication) -> Bool { false }
    func applicationShouldRestoreApplicationState(_ app: NSApplication) -> Bool { false }
}

let parent = getppid()
guard lifetimeOpen(3) else { _exit(12) }
watchLifetime(3, seconds: 20)
guard CommandLine.arguments.count == 1 else { _exit(13) }
guard pipeFD(0), pipeFD(1) else { _exit(14) }
guard trustedParent(parent) else { _exit(15) }
guard Bundle.main.executablePath == home + "/Helpers/AgendaViewer.app/Contents/MacOS/AgendaViewer" else { _exit(16) }
guard let token = challenge(FileHandle.standardInput.readData(ofLength: 37)) else { _exit(17) }
guard let lines = loadAgenda() else { _exit(18) }
guard trustedParent(parent) else { _exit(19) }
guard lifetimeOpen(3) else { _exit(20) }
// Fatal even after emitting the callback: parent requires clean wait status.
_ = NotificationCenter.default.addObserver(forName: NSApplication.didBecomeActiveNotification, object: nil, queue: nil) { _ in _exit(21) }
_ = NotificationCenter.default.addObserver(forName: NSWindow.didBecomeKeyNotification, object: nil, queue: nil) { _ in _exit(22) }
_ = NotificationCenter.default.addObserver(forName: NSWindow.didBecomeMainNotification, object: nil, queue: nil) { _ in _exit(23) }
let app = NSApplication.shared
private let noRestore = NoRestore()
app.delegate = noRestore
NSWindow.allowsAutomaticWindowTabbing = false
// LSUIElement already makes this accessory, and setting the current policy
// returns false. Require the resulting policy, not the return value.
_ = app.setActivationPolicy(.accessory)
guard app.activationPolicy() == .accessory else { _exit(24) }
guard !app.isActive else { _exit(25) }
app.finishLaunching()
guard lifetimeOpen(3) else { _exit(26) }
private let viewer = Viewer(lines, token)
app.run()
_exit(36)
