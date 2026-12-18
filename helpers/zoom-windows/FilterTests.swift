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
        precondition(normalWindows(rows, 4) == [8, 9])
        precondition(normalWindows(rows, 6) == [])
        precondition(normalWindows(rows, 5) == nil)
        precondition(normalWindows([], 4) == nil)
        precondition(normalWindows(rows + [[:]], 4) == nil)
        precondition(normalWindows(rows + [[owner: Int32(4), layer: 0]], 4) == nil)
        print("6 checks OK")
    }
}
