#!/bin/sh
# Exercise the production observer and writer with synthetic AX metadata.
set -eu
src=helpers/deskhand/Deskhand.swift
echo "$PWD/$src"; shasum -a 256 "$src"
{
echo 'import Foundation'
sed -n '/^\/\/ BEGIN agenda policy/,/^\/\/ END agenda policy/p' "$src"
cat <<'SWIFT'
final class AXUIElement: NSObject {
    let role: String
    var children: [AXUIElement]
    let processIdentifier = 1
    init(_ role: String, _ children: [AXUIElement] = []) {
        self.role = role
        self.children = children
    }
}
let agendaFile = "/fixture.pdf"
let document = URL(fileURLWithPath: agendaFile).absoluteString
let kAXChildrenAttribute = "AXChildren"
enum Status { case success, attributeUnsupported, failure }
final class Adapter {
    let owner: AXUIElement? = AXUIElement("AXApplication")
    let root: AXUIElement? = AXUIElement("AXApplication")
    var written: AXUIElement?
    let w = AXUIElement("AXWindow")
    let field = AXUIElement("AXTextField")
    let page = AXUIElement("AXStaticText")
    let tail = AXUIElement("AXGroup")
    let fault: String
    var trace = ""
    init(_ fault: String) {
        self.fault = fault
        var body = AXUIElement("AXScrollArea", [page])
        if ["AXTabGroup","AXWindow","AXTab"].contains(fault) {
            body = AXUIElement(fault,[body])
        }
        w.children = [AXUIElement("AXToolbar",[field]), body, tail]
        if fault == "late" { tail.children = [AXUIElement("AXTabGroup")] }
        if fault == "depth" { tail.children = [tail] }
        if fault == "width" { tail.children = Array(repeating: page, count: 257) }
        if fault == "budget" {
            tail.children = (0..<3).map { _ in AXUIElement("AXGroup",Array(repeating: page,count: 180)) }
        }
    }
    var checks = 0
    func window() -> AXUIElement? { checks += 1; return w }
    func quiet() -> Bool { true }
    func agendaPID(_ node: AXUIElement, _ pid: Int) -> Bool { true }
    func fixtureRead(_ node: AXUIElement, _ key: String) -> (Status, Any?) {
        if key == "AXChildren" { return (.success,node.children) }
        if key == "AXDocument" {
            if node == w { return (.success,document) }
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
        if key == "AXWindow" {
            if checks > 1 && node == field && fault == "changedWindow" { return nil }
            if node == page && fault == "unbound" { return nil }
            if node == page && fault == "foreign" || node == field && fault == "foreignField" {
                return AXUIElement("AXWindow")
            }
            return w
        }
        if key == "AXRole" { return node.role as NSString }
        return fixtureRead(node,key).1 as AnyObject?
    }
    func str(_ node: AXUIElement, _ key: String) -> String? { attr(node,key) as? String }
    func eligible(_ node: AXUIElement, _ ax: AXUIElement) -> Bool { fault != "decoy" }
    func fieldValue(_ node: AXUIElement) -> String? {
        if node == field { trace += "F"; return written == nil ? "" : "Cedar" }
        trace += "P"
        return "Cedar 14:30 UTC ROOM7\nMaple 16:00 UTC ROOM9"
    }
    func valueWrite(_ field: AXUIElement) -> Bool { trace += "W"; return true }
SWIFT
sed -n '/^    func window() -> AXUIElement? {/,/^    \/\/ Check actual exposure/p' "$src" | sed '1,/^    }$/d'
sed -n '/^    func write(_ field: AXUIElement)/,/^    }$/p' "$src"
cat <<'SWIFT'
}
var bad = false
for fault in ["ok","AXTabGroup","AXWindow","AXTab","late","tabs","tabButton","doc","error",
              "foreign","foreignField","unbound","decoy","depth","width","budget","beforeWrite","changedDoc","changedWindow","changedField"] {
    let a = Adapter(fault)
    let r = agendaTrial(start: { true }, observe: a.observe, quiet: a.quiet, write: { field in
        if fault == "beforeWrite" {
            a.trace += "|"
            a.tail.children = [AXUIElement("AXWindow")]
        }
        return a.write(field)
    }, close: { _ in a.trace += "C"; return true }, pause: {})
    let ok = fault == "ok" ? (r.setter == "verified" && a.trace.filter { $0 == "W" }.count == 1) :
        fault == "beforeWrite" ? a.trace.hasSuffix("|") : a.trace.isEmpty
    print(ok ? "PASS" : "FAIL", fault, "reads/actions=[\(a.trace)]")
    if !ok { bad = true }
}
exit(bad ? 9 : 0)
SWIFT
} | swift -swift-version 5 -
