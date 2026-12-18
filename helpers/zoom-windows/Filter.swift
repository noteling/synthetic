// Read-only public-test worker observation. No titles, images or AX.
import AppKit

func normalWindows(_ list: [[String: Any]], _ pid: Int32) -> [Int]? {
    guard !list.isEmpty else { return nil }
    var ids = [Int]()
    for item in list {
        guard let owner = item[kCGWindowOwnerPID as String] as? Int32 else { return nil }
        if owner != pid { continue }
        guard let layer = item[kCGWindowLayer as String] as? Int else { return nil }
        if layer != 0 { continue }
        guard let id = item[kCGWindowNumber as String] as? Int else { return nil }
        ids.append(id)
    }
    return ids
}
