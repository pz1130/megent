import AppKit
import ApplicationServices
import ScreenCaptureKit
import MEgentComputerCore
import OCUInput

@MainActor final class Driver {
    let instance = UUID().uuidString
    let tokens: TokenGate
    let monitor: HumanMonitor
    private let power = Power()
    let downloads = DownloadWatch()
    init(tokens: TokenGate, monitor: HumanMonitor) { self.tokens = tokens; self.monitor = monitor }

    func ping() -> [String: Any] {
        let bounds = CGDisplayBounds(CGMainDisplayID())
        return ["version": "ocu-native-2", "instance": instance,
                "backend": "open-computer-use", "upstream_revision": "79c552a5a7819bcd87474c6202414ef85152a6b9",
                "screen": ["w": Int(bounds.width), "h": Int(bounds.height), "scale": displayScale()],
                "perms": ["accessibility": AXIsProcessTrusted(), "screen_recording": CGPreflightScreenCaptureAccess(), "input_monitoring": monitor.ready]]
    }
    /// Ask macOS for the three permissions. Each call adds this helper to the matching list in
    /// System Settings; the system shows its own prompt when it still allows one.
    func requestPermissions() {
        let options = ["AXTrustedCheckOptionPrompt": true] as CFDictionary  // kAXTrustedCheckOptionPrompt
        _ = AXIsProcessTrustedWithOptions(options)
        if !CGPreflightScreenCaptureAccess() {
            _ = CGRequestScreenCaptureAccess()
            // The request alone may not list the app (macOS asks only once per app). A real
            // ScreenCaptureKit query is what puts it under "Screen & System Audio Recording".
            Task { _ = try? await SCShareableContent.excludingDesktopWindows(true, onScreenWindowsOnly: true) }
        }
        if !CGPreflightListenEventAccess() { _ = CGRequestListenEventAccess() }
    }
    func disconnected() {
        tokens.revoke(); downloads.stop(); try? power.hold(false)
    }
    func handle(_ req: [String: Any], generation: UInt64, sendEvent: @escaping ([String: Any]) -> Void) async throws -> [String: Any] {
        guard let op = req["op"] as? String else { throw HelperFailure("failed", "missing op") }
        if op == "ping" { return ping() }
        if op == "request_permissions" { requestPermissions(); return ping() }
        if ["windows", "element_at", "focused", "elements", "open_panel", "browser_url"].contains(op), !AXIsProcessTrusted() {
            throw HelperFailure("no_permission", "Accessibility permission is missing")
        }
        switch op {
        case "windows": return ["windows": AXDesktop.windows().map(\.json)]
        case "capture":
            guard let ids = req["window_ids"] as? [Int] else { throw HelperFailure("failed", "invalid window_ids") }
            let expected = req["expected_windows"] as? [[String: Any]]
            if req["expected_windows"] != nil && expected == nil { throw HelperFailure("not_found", "invalid capture binding") }
            return try await WindowCapture.capture(ids: ids, expected: expected)
        case "focused": return ["element": AXDesktop.focus().flatMap { AXDesktop.describe($0) } as Any? ?? NSNull()]
        case "element_at":
            let point = try self.point(req)
            return ["element": AXDesktop.element(at: point).flatMap { AXDesktop.describe($0) } as Any? ?? NSNull()]
        case "elements":
            let w = try AXDesktop.window(id: int(req, "window_id"))
            let expected = req["expected_window"]
            if let expected {
                guard let binding = expected as? [String: Any], TargetMatch.window(binding, w.json)
                else { throw HelperFailure("not_found", "AX window changed") }
            }
            guard let root = AXDesktop.windowElement(w) else { throw HelperFailure("not_found", "AX window unavailable") }
            let maxN = try int(req, "max")
            guard (1...1200).contains(maxN) else { throw HelperFailure("failed", "invalid max") }
            let elements = AXDesktop.walk(root, max: maxN).compactMap { AXDesktop.describe($0, window: w) }
            if let binding = expected as? [String: Any], try !TargetMatch.window(binding, AXDesktop.window(id: w.id).json) {
                throw HelperFailure("not_found", "AX window changed")
            }
            return ["elements": elements]
        case "open_panel":
            guard let panel = AXDesktop.panel() else { return ["panel": NSNull()] }
            return ["panel": panel.json]
        case "browser_url": return ["url": try AXDesktop.browserURL(int(req, "window_id")) as Any? ?? NSNull()]
        case "human_idle": return ["seconds": monitor.clock.idleSeconds()]
        case "hold_awake":
            guard let on = req["on"] as? Bool else { throw HelperFailure("failed", "invalid on") }
            try power.hold(on); return [:]
        case "clear_pasteboard": NSPasteboard.general.clearContents(); return [:]
        case "watch":
            guard let dirs = req["dirs"] as? [String] else { throw HelperFailure("failed", "invalid dirs") }
            downloads.send = sendEvent
            try downloads.start(dirs); return [:]
        default: break
        }
        guard screenOps.contains(op) else { throw HelperFailure("failed", "unsupported operation") }
        guard tokens.generation == generation else { throw HelperFailure("stale_token", "request belonged to a revoked lease") }
        let lease = InputLease(op: op, token: req["token"] as? String, tokens: tokens, human: monitor.clock, generation: generation)
        try lease.check()
        guard AXIsProcessTrusted(), monitor.ready else { throw HelperFailure("no_permission", "Accessibility and Input Monitoring are required") }
        let target: DispatchTarget?
        if let raw = req["target"] {
            guard let binding = raw as? [String: Any] else { throw HelperFailure("not_found", "invalid target binding") }
            target = try DispatchTarget(binding)
            try target?.validateOperation(op)
        } else {
            target = nil
        }
        var postedTypeChunk = false
        let input = OCUInputDriver { [monitor] event, pid, cleanup in
            // Revalidate monitoring and focus before EACH event, not just each request.
            if !cleanup {
                guard monitor.ready, AXIsProcessTrusted() else {
                    throw HelperFailure("no_permission", "input monitoring unavailable")
                }
                if let target {
                    try target.validate(event: event, pid: pid, afterTyping: postedTypeChunk)
                } else if let pid, try AXDesktop.focusedPID() != pid {
                    throw HelperFailure("not_found", "keyboard focus changed")
                }
            }
            try lease.perform(cleanup: cleanup) {
                event.setIntegerValueField(.eventSourceUserData, value: syntheticEventTag)
                event.timestamp = DispatchTime.now().uptimeNanoseconds
                if let pid { event.postToPid(pid) } else { event.post(tap: .cghidEventTap) }
            }
            if op == "type" && !cleanup { postedTypeChunk = true }
        }
        do {
            switch op {
            case "click":
                let p = try point(req)
                try input.click(x: p.x, y: p.y, button: req["button"] as? String ?? "left", count: int(req, "count"))
            case "move": let p = try point(req); try input.move(x: p.x, y: p.y)
            case "scroll":
                let p = try point(req), dx = try int(req, "dx"), dy = try int(req, "dy")
                guard let ix = Int32(exactly: dx), let iy = Int32(exactly: dy) else { throw HelperFailure("failed", "scroll overflow") }
                try input.scroll(x: p.x, y: p.y, dx: ix, dy: iy)
            case "drag":
                let a = try point(req, x: "x1", y: "y1"), b = try point(req, x: "x2", y: "y2")
                try target?.validateDrag(from: a, to: b)
                try input.drag(x1: a.x, y1: a.y, x2: b.x, y2: b.y)
            case "type": try input.typeText(string(req, "text", limit: 100_000), pid: target?.keyboardPID() ?? AXDesktop.focusedPID())
            case "key": try input.pressKey(string(req, "combo", limit: 200), pid: target?.keyboardPID() ?? AXDesktop.focusedPID())
            case "choose_file", "save_to": try fillPanel(req, op: op, input: input, lease: lease, target: target)
            case "open_app": return try await openApp(req, lease: lease)
            default: throw HelperFailure("failed", "unsupported input")
            }
            // Includes an input arriving during the final release/settle interval.
            try lease.check()
            return [:]
        } catch let error as HelperFailure {
            throw lease.dispatchFailure(error)
        } catch { throw HelperFailure("failed", String(describing: error)) }
    }

    private func int(_ req: [String: Any], _ key: String) throws -> Int {
        guard let n = req[key] as? NSNumber, CFGetTypeID(n) != CFBooleanGetTypeID(),
              n.doubleValue.isFinite, n.doubleValue.rounded() == n.doubleValue,
              abs(n.doubleValue) < 1e9 else { throw HelperFailure("failed", "invalid \(key)") }
        return n.intValue
    }
    private func string(_ req: [String: Any], _ key: String, limit: Int = 4096) throws -> String {
        guard let value = req[key] as? String, value.utf8.count <= limit, !value.contains("\0") else { throw HelperFailure("failed", "invalid \(key)") }
        return value
    }
    private func point(_ req: [String: Any], x: String = "x", y: String = "y") throws -> CGPoint {
        let point = try CGPoint(x: int(req, x), y: int(req, y))
        let displays = activeDisplayBounds()
        guard displays.contains(where: { $0.contains(point) }) else { throw HelperFailure("not_found", "point is off screen") }
        return point
    }
    private func fillPanel(_ req: [String: Any], op: String, input: OCUInputDriver, lease: InputLease, target: DispatchTarget?) throws {
        guard let panel = AXDesktop.panel(), panel.kind == (op == "choose_file" ? "open" : "save") else { throw HelperFailure("not_found", "standard file panel unavailable") }
        let pid = try target?.keyboardPID() ?? panel.window.pid
        try target?.validate(event: nil, pid: pid)
        let path: String
        if op == "choose_file" { path = try string(req, "path") }
        else {
            let dir = try string(req, "dir"), name = try string(req, "name", limit: 255)
            guard !name.isEmpty, !name.contains("/"), name != ".", name != ".." else { throw HelperFailure("failed", "invalid file name") }
            path = (dir as NSString).appendingPathComponent(name)
        }
        guard path.hasPrefix("/"), !path.contains("\n"), !path.contains("\r") else { throw HelperFailure("failed", "absolute path required") }
        func stillSamePanel() throws {
            try lease.check()
            if op == "save_to" {
                var st = stat()
                guard lstat(path, &st) != 0 && errno == ENOENT else {
                    throw HelperFailure("failed", "save destination already exists or is inaccessible")
                }
            }
            guard let current = AXDesktop.panel(), current.window.pid == panel.window.pid,
                  current.window.id == panel.window.id, CFEqual(current.element, panel.element)
            else { throw HelperFailure("not_found", "panel changed") }
        }
        try stillSamePanel()
        try input.pressKey("cmd+shift+g", pid: pid)
        Thread.sleep(forTimeInterval: 0.2)
        try stillSamePanel()
        try input.pressKey("cmd+a", pid: pid)
        try input.typeText(path, pid: pid)
        try input.pressKey("return", pid: pid)
        Thread.sleep(forTimeInterval: 0.2)
        try stillSamePanel()
        try input.pressKey("return", pid: pid)
    }
    private func openApp(_ req: [String: Any], lease: InputLease) async throws -> [String: Any] {
        let bundle = try string(req, "bundle_id", limit: 255)
        guard let args = req["args"] as? [String], args.count <= 64, args.allSatisfy({ !$0.contains("\0") && $0.utf8.count <= 8192 }),
              let newInstance = req["new_instance"] as? Bool else { throw HelperFailure("failed", "invalid application arguments") }
        guard let url = NSWorkspace.shared.urlForApplication(withBundleIdentifier: bundle) else { throw HelperFailure("not_found", "application not installed") }
        let config = NSWorkspace.OpenConfiguration()
        config.arguments = args; config.createsNewApplicationInstance = newInstance; config.activates = true
        let app: NSRunningApplication = try await withCheckedThrowingContinuation { continuation in
            do {
                try lease.perform {
                    NSWorkspace.shared.openApplication(at: url, configuration: config) { app, error in
                        if let app { continuation.resume(returning: app) }
                        else { continuation.resume(throwing: error ?? HelperFailure("failed", "application launch failed")) }
                    }
                }
            } catch { continuation.resume(throwing: error) }
        }
        try lease.check()
        return ["pid": app.processIdentifier]
    }
}
