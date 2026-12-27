#!/bin/sh
set -eu
src=helpers/deskhand4/Deskhand.swift
echo "$PWD/$src"; shasum -a 256 "$src"
grep -q 'class ExternalFront' "$src" || { echo 'FAIL no monitoring before spawn'; exit 1; }
{
cat <<'SWIFT'
import Foundation
let parentID = "parent", viewerID = "viewer"
final class NSRunningApplication: NSObject {
    var isActive = true, isTerminated = false
    var processIdentifier: Int32 = 101
    var bundleIdentifier: String? = "other"
}
final class NSWorkspace {
    static let shared = NSWorkspace()
    let notificationCenter = NotificationCenter()
    static let didActivateApplicationNotification = Notification.Name("gain")
    static let didDeactivateApplicationNotification = Notification.Name("loss")
    var frontmostApplication: NSRunningApplication?
    func fire(_ n: Notification.Name) { notificationCenter.post(name:n, object:nil) }
}
SWIFT
sed -n '/^private final class ExternalFront/,/^}/p' "$src"
cat <<'SWIFT'
var bad = false
for fault in ["ok","parent","viewer","self","unknown","invalid","nil","inactive","dead","lost","swap","away","back","departed","before"] {
    let ws = NSWorkspace.shared
    let a = NSRunningApplication()
    if fault == "parent" { a.bundleIdentifier = parentID }
    if fault == "viewer" { a.bundleIdentifier = viewerID }
    if fault == "self" { a.processIdentifier = getpid() }
    if fault == "invalid" { a.processIdentifier = -1 }
    if fault == "unknown" { a.bundleIdentifier = nil }
    ws.frontmostApplication = fault == "nil" ? nil : a
    let gate = ExternalFront()
    if fault == "before" { ws.fire(NSWorkspace.didActivateApplicationNotification) }
    let initial = gate.same()
    if fault == "inactive" { a.isActive = false }
    if fault == "dead" { a.isTerminated = true }
    if fault == "lost" { ws.frontmostApplication = nil }
    if fault == "swap" { ws.frontmostApplication = NSRunningApplication() }
    if fault == "away" { ws.fire(NSWorkspace.didDeactivateApplicationNotification) }
    if fault == "back" { ws.fire(NSWorkspace.didActivateApplicationNotification) }
    if fault == "departed" {
        ws.frontmostApplication = NSRunningApplication()
        _ = gate.same()
        ws.frontmostApplication = a
    }
    let started = ["ok","inactive","dead","lost","swap","away","back","departed"].contains(fault)
    if (initial == true) != started || (gate.same() == true) != (fault == "ok") {
        bad = true; print("FAIL",fault)
    }
}
exit(bad ? 1 : 0)
SWIFT
} | swift -swift-version 5 -
echo PASS
