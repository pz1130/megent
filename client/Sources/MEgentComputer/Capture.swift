import AppKit
import ScreenCaptureKit
import MEgentComputerCore

enum WindowCapture {
    @MainActor static func capture(ids: [Int], expected: [[String: Any]]?) async throws -> [String: Any] {
        guard CGPreflightScreenCaptureAccess() else { throw HelperFailure("no_permission", "Screen Recording permission is missing") }
        guard !ids.isEmpty, ids.count <= 64, Set(ids).count == ids.count else { throw HelperFailure("failed", "invalid window list") }
        let bindings = expected ?? []
        if expected != nil {
            guard bindings.compactMap({ $0["id"] as? Int }) == ids, bindings.count == ids.count
            else { throw HelperFailure("not_found", "capture targets do not match selected windows") }
        }
        func validate() throws {
            let current = AXDesktop.windows()
            for binding in bindings {
                guard let id = binding["id"] as? Int, let window = current.first(where: { $0.id == id }),
                      TargetMatch.window(binding, window.json) else {
                    throw HelperFailure("not_found", "capture window changed")
                }
            }
        }
        try validate()
        let content = try await SCShareableContent.excludingDesktopWindows(true, onScreenWindowsOnly: true)
        let windows = try ids.map { id -> SCWindow in
            guard let w = content.windows.first(where: { Int($0.windowID) == id }) else { throw HelperFailure("not_found", "window disappeared") }
            if let binding = bindings.first(where: { $0["id"] as? Int == id }) {
                guard let app = w.owningApplication, app.processID == binding["pid"] as? Int32,
                      app.bundleIdentifier == binding["bundle_id"] as? String,
                      Int(w.frame.minX) == binding["x"] as? Int, Int(w.frame.minY) == binding["y"] as? Int,
                      Int(w.frame.width) == binding["w"] as? Int, Int(w.frame.height) == binding["h"] as? Int else {
                    throw HelperFailure("not_found", "capture source changed")
                }
            }
            return w
        }
        let bounds = windows.reduce(CGRect.null) { $0.union($1.frame) }.integral
        guard bounds.width > 0, bounds.height > 0, bounds.width <= 8192, bounds.height <= 8192 else {
            throw HelperFailure("failed", "capture bounds exceed limits")
        }
        let scale = displayScale()
        guard bounds.width * bounds.height * scale * scale <= 32_000_000,
              let ctx = CGContext(data: nil, width: Int(bounds.width * scale), height: Int(bounds.height * scale),
                                  bitsPerComponent: 8, bytesPerRow: 0, space: CGColorSpaceCreateDeviceRGB(),
                                  bitmapInfo: CGImageAlphaInfo.premultipliedLast.rawValue) else { throw HelperFailure("failed", "capture too large") }
        ctx.setFillColor(CGColor(gray: 0, alpha: 1)); ctx.fill(CGRect(x: 0, y: 0, width: ctx.width, height: ctx.height))
        // Back to front, only the explicitly supplied window IDs. No desktop,
        // wallpaper, menu bar or unrelated applications enter the image.
        let order = Dictionary(uniqueKeysWithValues: AXDesktop.windows().map { ($0.id, $0.z) })
        for w in windows.sorted(by: { (order[Int($0.windowID)] ?? 0) > (order[Int($1.windowID)] ?? 0) }) {
            try validate()
            let filter = SCContentFilter(desktopIndependentWindow: w)
            let config = SCStreamConfiguration()
            config.width = Int(w.frame.width * scale); config.height = Int(w.frame.height * scale)
            config.showsCursor = false
            config.ignoreShadowsSingleWindow = true
            let image = try await SCScreenshotManager.captureImage(contentFilter: filter, configuration: config)
            try validate()
            let target = CGRect(x: (w.frame.minX - bounds.minX) * scale,
                                y: (bounds.maxY - w.frame.maxY) * scale,
                                width: w.frame.width * scale, height: w.frame.height * scale)
            ctx.draw(image, in: target)
        }
        guard let image = ctx.makeImage(), let data = NSBitmapImageRep(cgImage: image).representation(using: .png, properties: [:]) else {
            throw HelperFailure("failed", "PNG encoding failed")
        }
        // HelperComputer's line reader is bounded at 16 MiB.
        guard data.count < 11_000_000 else { throw HelperFailure("failed", "PNG exceeds transport limit") }
        return ["png": data.base64EncodedString(), "width": image.width, "height": image.height,
                "scale": scale, "origin_x": Int(bounds.minX), "origin_y": Int(bounds.minY)]
    }
}
