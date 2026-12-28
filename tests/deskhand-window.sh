#!/bin/sh
# Production AgendaSession against the real AppKit viewer window, in one
# process. The window is never ordered in: no display, focus or AX trust needed.
set -eu
src=helpers/deskhand4/Deskhand.swift
v=helpers/deskhand4/AgendaViewer.swift
echo "$PWD/$src"; shasum -a 256 "$src" "$v"
dir=$(mktemp -d); trap 'rm -rf "$dir"' EXIT
{
sed '/^let parent = getppid()/,$d; /^        window.order(.below, relativeTo: 0)$/d' "$v"
sed -n '/^\/\/ BEGIN agenda policy/,/^\/\/ END agenda policy/p' "$src"
sed -n '/^enum OpenFailure/,/^func launchViewer/{ /^func launchViewer/!p; }' "$src"
sed -n '/^func attr(/,/^}/p; /^func str(/p; /^func fixtureRead(/,/^}/p; /^func valueSettable(/,/^}/p; /^func fieldValue(/,/^}/p; /^func valueWrite(/,/^}/p' "$src"
sed -n '/^private func agendaNodes/,/^func runViewer/{ /^func runViewer/!p; }' "$src"
cat <<'SWIFT'
var quiets = 0
func valueQuiet() -> Bool { quiets += 1; return true }
func ticks() -> UInt64 { 0 }
let nativeStart: UInt64 = 0
private struct Front { func same() -> Bool? { true } }
private final class ViewerChild {
    let report = OpenTrace(), front = Front()
    let turns = ViewerTurns(pump: { _ in .timedOut })
    let token = UUID().uuidString
    var bindings = 0
    init(_ digest: String, _ job: String) {}
    func live() -> Bool { true }
    func launch(_ quiet: () -> Bool) -> Bool { true }
    func current(_ owner: NSRunningApplication?, _ quiet: () -> Bool) -> NSRunningApplication? { bindings += 1; return .current }
    func pending() -> Bool { true }
    func confirm(_ quiet: () -> Bool) -> Bool { viewer.actions.clean }
}
// AppKit lists only shown windows. Everything below the list is unmodified.
private final class App: NSApplication {
    override func accessibilityWindows() -> [Any]? { [viewer.window] }
}
let app = App.shared
_ = app.setActivationPolicy(.prohibited)
app.finishLaunching()
private let s = AgendaSession("", "")
private let viewer = Viewer(loadAgenda()!, s.child.token)
if CommandLine.arguments.count > 1 {
    if CommandLine.arguments[1] == "document" { viewer.window.representedURL = URL(fileURLWithPath: "/fixture") }
    if CommandLine.arguments[1] == "standard" { viewer.window.setAccessibilitySubrole(.standardWindow) }
}
s.owner = .current
s.root = AXUIElementCreateApplication(getpid())
s.original = s.window()
private let r = agendaTrial(start: { s.original != nil }, observe: s.observe, quiet: s.quiet,
                    write: s.write, close: s.finish, pause: {})
print("\nstage", r.stage, "setter", r.setter, "slot", r.slot, "result", r.result, "closed", r.closed,
      "failure", s.child.report.first.map { "\($0)" } ?? "-", "detail", s.child.report.detail ?? "-",
      "bindings", s.child.bindings, "quiets", quiets, "turns", s.child.turns.vectors.count)
if viewer.window.isVisible { print("FAIL window shown"); exit(2) }
exit(r.closed && r.stage == "complete" ? 0 : 1)
SWIFT
} > "$dir/main.swift"
if grep -q 'window.order\|orderFront' "$dir/main.swift"; then echo 'FAIL would show a window'; exit 1; fi
# On an older source without the detail, still report the stage and failure.
grep -q 'var detail' "$dir/main.swift" || printf 'extension OpenTrace { var detail: String? { nil } }\n' >> "$dir/main.swift"
swiftc -swift-version 5 -o "$dir/run" "$dir/main.swift"
bad=0
expect() { # fault, exit, line
    rc=0; "$dir/run" ${1:+"$1"} > "$dir/out" 2>&1 || rc=$?
    out=$(tr -d '\000' < "$dir/out")
    echo "${1:-real} rc=$rc: $out"
    if [ "$rc" != "$2" ] || ! printf '%s' "$out" | grep -q "$3"; then echo "FAIL ${1:-real}"; bad=1; fi
}
expect '' 0 'stage complete setter verified slot true result true closed true failure - detail - bindings'
expect document 1 'stage open setter untouched .*failure documentPresent'
expect standard 1 'stage open setter untouched .*failure subrole detail window:AXStandardWindow'
exit $bad
