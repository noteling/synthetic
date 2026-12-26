#!/bin/sh
# Exercise the production observer and writer with synthetic AX metadata.
set -eu
src=helpers/deskhand/Deskhand.swift
echo "$PWD/$src"; shasum -a 256 "$src"
{
echo 'import Foundation; import ApplicationServices'
sed -n '/^\/\/ BEGIN agenda policy/,/^\/\/ END agenda policy/p' "$src"
sed -n '/^enum OpenFailure/,/^func launchViewer/{ /^func launchViewer/!p; }' "$src"
grep -q '^final class OpenTrace' "$src" || echo 'final class OpenTrace { let first: String? = nil }'
grep -q 'class ViewerTurns' "$src" || echo 'class ViewerTurns {
    init(now: () -> UInt64, service: (UInt64) -> Bool) {}
    func turn(_ report: OpenTrace, _ quiet: () -> Bool) -> Bool { true }
}'
cat <<'SWIFT'
final class AXUIElement: NSObject {
    let role: String
    var children: [AXUIElement]
    let processIdentifier = 1, isActive = false
    init(_ role: String, _ children: [AXUIElement] = []) {
        self.role = role
        self.children = children
    }
}
let agendaFile = "/fixture.pdf" // retained to exercise the old observer on base
let kAXChildrenAttribute = "AXChildren"
enum Status { case success, attributeUnsupported, failure, noValue }
final class Adapter {
    let report = OpenTrace()
    let owner: AXUIElement? = AXUIElement("AXApplication")
    let root: AXUIElement? = AXUIElement("AXApplication")
    var written: AXUIElement?
    let w = AXUIElement("AXWindow")
    var closeButton = AXUIElement("AXButton")
    var buttonReads = 0
SWIFT
sed -n '/^private func agendaFlag/,/^}/p' "$src"
cat <<'SWIFT'
    func AXUIElementCopyElementAtPosition(_ ax: AXUIElement, _ x: Float, _ y: Float, _ hit: inout AXUIElement?) -> Status {
        hit = field; return .success
    }
    var originalClose: AXUIElement?
    var directNodes = [AXUIElement]()
    func valueSettable(_ field: AXUIElement) -> Bool { fault != "readonly" }
    func agendaNodes(_ node: AXUIElement, _ key: String) -> [AXUIElement]? {
        if key == "AXWindows" { return [w] }
        if fault == "finalUnknown" { return node.children + [AXUIElement("AXOther")] }
        return node.children
    }
    func pending() -> Bool { fault != "earlyClose" }
    func confirm(_ quiet: () -> Bool) -> Bool { quiet() }
    var child: Adapter { self }
    func AXUIElementGetTypeID() -> CFTypeID { CFGetTypeID(closeButton) }
    var kAXPressAction: String { "AXPress" }
    func AXUIElementPerformAction(_ node: AXUIElement, _ key: CFString) -> Status {
        trace += "C"
        return .success
    }
    let field = AXUIElement("AXTextField")
    let page = AXUIElement("AXStaticText")
    let tail = AXUIElement("AXStaticText")
    let heading = AXUIElement("AXStaticText")
    let hit = AXUIElement("AXStaticText")
    let group = AXUIElement("AXGroup")
    let fault: String
    var trace = ""
    init(_ fault: String) {
        self.fault = fault
        var body = page
        if ["AXTabGroup","AXWindow","AXTab"].contains(fault) {
            body = AXUIElement(fault,[body])
        }
        w.children = [field,body,tail,closeButton]
        if fault == "missingClose" { w.children.removeLast() }
        if fault == "doubleClose" { w.children.append(AXUIElement("AXButton")) }
        if fault == "unknown" { w.children.append(AXUIElement("AXOther")) }
        if fault == "duplicateNode" { w.children.append(page) }
        if fault == "misplaced" { w.children.append(hit) }
        if fault == "AXSheet" { w.children.append(AXUIElement("AXSheet")) }
        if fault == "late" { tail.children = [AXUIElement("AXTabGroup")] }
        if fault == "depth" { tail.children = [tail] }
        if fault == "width" { tail.children = Array(repeating: page, count: 257) }
        if fault == "budget" {
            tail.children = (0..<3).map { _ in AXUIElement("AXGroup",Array(repeating: page,count: 180)) }
        }
    }
    var checks = 0
    var original: AXUIElement? { w }
    var front: Adapter { self }
    let token = "token"
    func same() -> Bool? { true }
    func current(_ app: AXUIElement, _ quiet: () -> Bool) -> AXUIElement? { checks += 1; return app }
    var focused = true
    var enabled = true
    func refresh() -> Bool {
        if written != nil { buttonReads += 1 }
        return turns.turn(report, quiet)
    }
    func quiet() -> Bool { true }
    var clock: UInt64 = 0
    lazy var turns = ViewerTurns(now: { [unowned self] in clock }, pump: { [unowned self] ns in
        clock += ns
        return callback() ? .timedOut : .stopped
    })
    var nested = false
    func callback() -> Bool {
        if (written == nil && trace.contains("|") && fault == "slow") ||
            (buttonReads > 0 && fault == "slowClose") { clock += 100_000_000 }
        if !nested && ((written == nil && trace.contains("|") && fault == "nested") ||
            (buttonReads > 0 && fault == "nestedClose")) {
            nested = true
            if written == nil { _ = write(field) } else { _ = finish(w) }
        }
        if written == nil && trace.contains("|") {
            if fault == "swap" { w.children.removeFirst() }
            if fault == "blur" { focused = false }
            if fault == "stop" { return false }
        }
        if buttonReads > 0 {
            if ["swapClose","closeSwap"].contains(fault) {
                closeButton = AXUIElement("AXButton")
                w.children[3] = closeButton
            }
            if fault == "disable" { enabled = false }
            if fault == "blurClose" { focused = false }
            if fault == "stopClose" { return false }
        }
        return true
    }
    func agendaPID(_ node: AXUIElement, _ pid: Int) -> Bool { node != tail || fault != "pid" }
    func fixtureRead(_ node: AXUIElement, _ key: String) -> (Status, Any?) {
        if key == "AXChildren" { return (.success,node.children) }
        if key == "AXTabs" && fault == "emptyTabs" { return (.noValue,nil) }
        if key == "AXTabs" && fault == "errorTabs" { return (.failure,nil) }
        if key == "AXDocument" && fault == "emptyDoc" { return (.noValue,nil) }
        if key == "AXDocument" {
            if node == w && fault == "windowDoc" { return (.success,"doc") }
            if checks > 1 && node == field && fault == "changedDoc" { return (.success,"foreign") }
            if node == tail && fault == "doc" { return (.success,"file:///other.pdf") }
            if node == tail && fault == "error" { return (.failure,nil) }
        }
        if key == "AXTabs" && fault == "tabs" && node == w { return (.success,[tail]) }
        if key == "AXSubrole" && node == tail && fault == "tabButton" { return (.success,"AXTabButton") }
        if key == "AXSubrole" && node == field {
            return (.success,(fault == "decoy" || checks > 1 && fault == "changedField") ? "AXOther" : "AXSearchField")
        }
        return (.attributeUnsupported,nil)
    }
    func attr(_ node: AXUIElement, _ key: String) -> AnyObject? {
        if key == "AXMinimized" { return fault == "missingMin" ? nil : (fault == "mini") as NSNumber }
        if key == "AXFocusedWindow" { return w }
        if node == w && key == "AXIdentifier" { return token as NSString }
        if node == w && key == "AXSubrole" { return "AXStandardWindow" as NSString }
        if key == "AXFocusedUIElement" { return field }
        if key == "AXParent" {
            if node == field && fault == "badParent" || node == closeButton && fault == "badCloseParent" { return group }
            return node == hit || node == heading ? group : w
        }
        if key == "AXSize" {
            var size = node == w ? CGSize(width:400,height:300) : CGSize(width:50,height:25)
            if fault == "tiny" && node == field { size.width = 1 }
            return AXValueCreate(.cgSize,&size)
        }
        if key == "AXPosition" {
            var pos = CGPoint.zero
            if node == field && fault == "outside" || node == closeButton && fault == "outsideClose" { pos.x = 351 }
            if node == field && fault == "nan" { pos.x = .nan }
            return AXValueCreate(.cgPoint,&pos)
        }
        if key == "AXEnabled" { return (enabled && !(node == field && fault == "disabled") && !(node == closeButton && fault == "disabledClose")) as NSNumber }
        if key == "AXFocused" {
            if fault == "unknownFocus" { return nil }
            if fault == "numericFocus" { return NSNumber(value:0) }
            return (!focused || fault == "active") as NSNumber
        }
        if key == "AXCloseButton" {
            buttonReads += 1
            if fault == "closeSwap" && buttonReads > 1 { return AXUIElement("AXButton") }
            return closeButton
        }
        if key == "AXSubrole" && node == closeButton { return "AXCloseButton" as NSString }
        if key == "AXWindow" {
            if checks > 1 && node == field && fault == "changedWindow" { return nil }
            if node == page && fault == "unbound" { return nil }
            if node == page && fault == "foreign" || node == field && fault == "foreignField" {
                return AXUIElement("AXWindow")
            }
            return w
        }
        if key == "AXIdentifier" {
            if node.role == "AXButton" { return (fault == "wrongClose" ? "wrong" : "agenda-close") as NSString }
            if node == field { return "query" as NSString }
            if node == page { return "body-0" as NSString }
            if node == tail { return (fault == "duplicateID" ? "body-0" : "body-1") as NSString }
            if node == group { return "results" as NSString }
            if node == heading { return "heading" as NSString }
            if node == hit { return "hit-0" as NSString }
        }
        if key == "AXRole" { return node.role as NSString }
        return fixtureRead(node,key).1 as AnyObject?
    }
    func str(_ node: AXUIElement, _ key: String) -> String? { attr(node,key) as? String }

    func fieldValue(_ node: AXUIElement) -> String? {
        if node == field { trace += "F"; return written == nil ? "" : "Cedar" }
        trace += "P"
        if node == heading { return fault == "badHeading" ? "Other" : "Search Results" }
        if node == hit && fault == "echo" { return "Cedar" }
        return node == page ? "Maple 16:00 UTC ROOM9" : "Cedar 14:30 UTC ROOM7"
    }
    func valueWrite(_ field: AXUIElement) -> Bool {
        trace += "W"
        group.children = [heading,hit]
        if fault == "extraHit" { group.children.append(hit) }
        w.children.append(group)
        return true
    }
SWIFT
sed -n '/^    func window() -> AXUIElement? {/,/^    func write(_ field: AXUIElement)/p' "$src" | sed '$d'
sed -n '/^    func write(_ field: AXUIElement)/,/^    }$/p' "$src"
sed -n '/^    func finish(_ w: AXUIElement)/,/^    }$/p' "$src"
cat <<'SWIFT'
}
var bad = false
for (fault, reason) in [("tabs","tabsPresent"),("errorTabs","tabsError"),("emptyTabs","tabsEmpty"),
                        ("windowDoc","documentPresent"),("emptyDoc","documentEmpty"),("error","documentError")] {
    let a = Adapter(fault)
    if a.isolated(fault == "error" ? a.tail : a.w) || a.report.first.map({ String(describing:$0) }) != reason {
        print("FAIL class", fault)
        bad = true
    }
}
for fault in ["nested","slow","nestedClose","slowClose","swap","blur","stop","swapClose","disable","blurClose","stopClose"] {
    let a = Adapter(fault)
    let r = agendaTrial(start: { true }, observe: a.observe, quiet: a.quiet, write: {
        a.trace += "|"; return a.write($0)
    }, close: a.finish, pause: {})
    let ok = !r.closed && !a.trace.contains("C") && a.trace.contains("W") == ["slowClose","nestedClose","swapClose","disable","blurClose","stopClose"].contains(fault)
    print(ok ? "PASS" : "FAIL", fault, a.trace)
    if !ok { bad = true }
}
for fault in ["mini","missingMin","outside","outsideClose","tiny","nan","wrongClose","disabledClose","missingClose","doubleClose","badParent","badCloseParent","active","unknownFocus","numericFocus","readonly","disabled"] {
    let a = Adapter(fault)
    _ = agendaTrial(start: { true }, observe: a.observe, quiet: a.quiet, write: a.write, close: a.finish, pause: {})
    if a.trace.contains("W") { bad = true; print("FAIL",fault) }
}
for fault in ["ok","AXTabGroup","AXWindow","AXTab","late","tabs","AXSheet","unknown","duplicateID","duplicateNode","pid","windowDoc",
              "misplaced","badHeading","echo","extraHit","finalUnknown","closeSwap","earlyClose","lateHit","tabButton","doc","error",
              "foreign","foreignField","unbound","decoy","depth","width","budget","beforeWrite","changedDoc","changedWindow","changedField"] {
    let a = Adapter(fault)
    let r = agendaTrial(start: { true }, observe: a.observe, quiet: a.quiet, write: { field in
        if fault == "beforeWrite" {
            a.trace += "|"
            a.tail.children = [AXUIElement("AXWindow")]
        }
        return a.write(field)
    }, close: { w in
        if fault == "lateHit" { a.group.children = [a.heading] }
        return a.finish(w)
    }, pause: {})
    let ok = fault == "ok" ? (r.closed && r.setter == "verified" && a.trace.filter { $0 == "W" }.count == 1) :
        ["badHeading","echo","extraHit","finalUnknown","closeSwap","earlyClose","lateHit"].contains(fault) ? (a.trace.contains("W") && !a.trace.contains("C")) :
        fault == "beforeWrite" ? a.trace.hasSuffix("|") : a.trace.isEmpty
    print(ok ? "PASS" : "FAIL", fault, "reads/actions=[\(a.trace)]")
    if !ok { bad = true }
}
exit(bad ? 9 : 0)
SWIFT
} | swift -swift-version 5 -
