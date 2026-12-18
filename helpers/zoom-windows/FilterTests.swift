// Compile with Filter.swift only. No real window access.
import AppKit

@main struct FilterTests {
    static func main() {
        let owner = kCGWindowOwnerPID as String
        let layer = kCGWindowLayer as String
        let number = kCGWindowNumber as String
        let rows: [[String: Any]] = [
            [owner: NSNumber(value: 5)],
            [owner: NSNumber(value: 4), layer: 2, number: 77],
            [owner: NSNumber(value: 4), layer: 0, number: NSNumber(value: 8)],
            [owner: NSNumber(value: 4), layer: 0, number: 9],
        ]
        // Both new IDs count even when only one is on layer zero.
        guard zoomWindows(rows, 4) == [77, 8, 9] else {
            print("missing Zoom window across layers")
            exit(1)
        }
        precondition(zoomWindows(rows, 6) == [])
        precondition(zoomWindows(rows, 5) == nil)
        precondition(zoomWindows([], 4) == nil)
        precondition(zoomWindows(rows + [[:]], 4) == nil)
        precondition(zoomWindows(rows + [[owner: Int32(4), layer: 0]], 4) == nil)
        print("6 checks OK")
    }
}
