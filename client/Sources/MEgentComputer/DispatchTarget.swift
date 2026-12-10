import AppKit
import ApplicationServices
import MEgentComputerCore

@MainActor final class DispatchTarget {
    private var boundFocus: AXUIElement?
    struct PointTarget {
        let point: CGPoint
        let window: [String: Any]
        let element: [String: Any]?
    }

    let points: [PointTarget]
    let focus: [String: Any]?
    let focusWindow: [String: Any]?
    let panel: [String: Any]?
    let panelWindow: [String: Any]?
    let browserURLs: [([String: Any], String, AXDesktop.DocumentBinding)]

    init(_ raw: [String: Any]) throws {
        guard let rawPoints = raw["points"] as? [[String: Any]], rawPoints.count <= 2,
              let rawURLs = raw["browser_urls"] as? [[Any]], rawURLs.count <= 8 else {
            throw HelperFailure("not_found", "invalid target binding")
        }
        points = try rawPoints.map {
            guard let x = $0["x"] as? Int, let y = $0["y"] as? Int, let window = $0["window"] as? [String: Any] else {
                throw HelperFailure("not_found", "invalid pointer target")
            }
            return PointTarget(point: CGPoint(x: x, y: y), window: window, element: $0["element"] as? [String: Any])
        }
        browserURLs = try rawURLs.map {
            guard $0.count == 2, let window = $0[0] as? [String: Any], let url = $0[1] as? String else {
                throw HelperFailure("not_found", "invalid URL binding")
            }
            guard let id = window["id"] as? Int, let doc = try AXDesktop.documentBinding(id) else {
                throw HelperFailure("not_found", "browser document unavailable")
            }
            return (window, url, doc)
        }
        focus = raw["focus"] as? [String: Any]
        focusWindow = raw["focus_window"] as? [String: Any]
        panel = raw["panel"] as? [String: Any]
        panelWindow = raw["panel_window"] as? [String: Any]
    }

    func validateOperation(_ op: String) throws {
        let valid: Bool
        switch op {
        case "click", "move", "scroll": valid = points.count == 1 && focus == nil && panel == nil
        case "drag": valid = points.count == 2 && focus == nil && panel == nil
        case "type": valid = points.isEmpty && focus != nil && focusWindow != nil && panel == nil
        case "key":
            valid = points.isEmpty && ((focus != nil && focusWindow != nil) != (panel != nil && panelWindow != nil))
        case "choose_file", "save_to": valid = points.isEmpty && panel != nil && panelWindow != nil && focus == nil
        default: valid = false
        }
        guard valid else { throw HelperFailure("not_found", "target does not describe the requested operation") }
    }

    private func top(_ point: CGPoint, in windows: [NativeWindow]) -> NativeWindow? {
        windows.first { $0.bounds.contains(point) }
    }

    func validateDrag(from: CGPoint, to: CGPoint) throws {
        guard points.count == 2, points[0].point == from, points[1].point == to
        else { throw HelperFailure("not_found", "drag endpoints do not match the target binding") }
    }

    func validate(event: CGEvent?, pid: pid_t?, afterTyping: Bool = false) throws {
        for (expected, url, document) in browserURLs {
            guard let id = expected["id"] as? Int,
                  try TargetMatch.window(expected, AXDesktop.window(id: id).json, afterTyping: afterTyping && id == focusWindow?["id"] as? Int),
                  document.read() == url, AXDesktop.matchingWindow(document.element)?.id == id else {
                throw HelperFailure("not_found", "browser page changed")
            }
        }
        if !points.isEmpty {
            for point in points {
                let observed = AXDesktop.element(at: point.point).flatMap { AXDesktop.describe($0) }
                guard TargetMatch.element(point.element, observed)
                else { throw HelperFailure("not_found", "pointer target element changed") }
            }
            let windows = AXDesktop.windows()
            for point in points {
                guard let window = top(point.point, in: windows), TargetMatch.window(point.window, window.json)
                else { throw HelperFailure("not_found", "pointer target window changed") }
            }
            if let event {
                guard let window = top(event.location, in: windows),
                      points.contains(where: { TargetMatch.window($0.window, window.json) }),
                      points.count > 1 || event.location == points[0].point else {
                    throw HelperFailure("not_found", "pointer event left the requested target")
                }
            }
        }
        if let focus, let expected = focusWindow {
            guard let el = AXDesktop.focus(), let window = AXDesktop.matchingWindow(el),
                  TargetMatch.window(expected, window.json, afterTyping: afterTyping),
                  TargetMatch.element(focus, AXDesktop.describe(el, window: window), afterTyping: afterTyping),
                  boundFocus.map({ CFEqual($0, el) }) ?? true,
                  NSWorkspace.shared.frontmostApplication?.processIdentifier == window.pid,
                  pid == nil || pid == window.pid else {
                throw HelperFailure("not_found", "keyboard target changed")
            }
            boundFocus = el
        }
        if let panel, let expected = panelWindow {
            guard let actual = AXDesktop.panel(),
                  TargetMatch.window(expected, actual.window.json), TargetMatch.panel(panel, actual.json),
                  NSWorkspace.shared.frontmostApplication?.processIdentifier == actual.window.pid,
                  pid == nil || pid == actual.window.pid else {
                throw HelperFailure("not_found", "active file panel changed")
            }
        }
    }

    func keyboardPID() throws -> pid_t {
        guard let rawPID = (focusWindow ?? panelWindow)?["pid"] as? Int, let pid = pid_t(exactly: rawPID)
        else { throw HelperFailure("not_found", "missing bound keyboard PID") }
        return pid
    }
}
