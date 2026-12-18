import AppKit

func zoom() -> (Int32, Int64)? {
    let apps = NSRunningApplication.runningApplications(withBundleIdentifier: "us.zoom.xos")
    guard apps.count == 1, let app = apps.first, !app.isTerminated,
          let start = app.launchDate else { return nil }
    return (app.processIdentifier, Int64(start.timeIntervalSince1970 * 1000))
}

// Include minimized and off-screen windows; reject process churn during the scan.
guard let before = zoom(),
      let rows = CGWindowListCopyWindowInfo(.optionAll, kCGNullWindowID) as? [[String: Any]],
      let ids = normalWindows(rows, before.0),
      let after = zoom(), before == after else { exit(1) }
print(([Int(before.0), Int(before.1)] + ids).description)
