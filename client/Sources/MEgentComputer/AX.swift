import AppKit
import ApplicationServices
import MEgentComputerCore

func axValue(_ element: AXUIElement, _ key: String) -> CFTypeRef? {
    var value: CFTypeRef?
    guard AXUIElementCopyAttributeValue(element, key as CFString, &value) == .success else { return nil }
    return value
}
func axElement(_ element: AXUIElement, _ key: String) -> AXUIElement? {
    guard let value = axValue(element, key), CFGetTypeID(value) == AXUIElementGetTypeID() else { return nil }
    return (value as! AXUIElement)
}
func axString(_ element: AXUIElement, _ key: String) -> String { axValue(element, key) as? String ?? "" }
func axRect(_ element: AXUIElement) -> CGRect? {
    guard let p = axValue(element, kAXPositionAttribute), CFGetTypeID(p) == AXValueGetTypeID(),
          let s = axValue(element, kAXSizeAttribute), CFGetTypeID(s) == AXValueGetTypeID() else { return nil }
    var point = CGPoint.zero, size = CGSize.zero
    guard AXValueGetValue(p as! AXValue, .cgPoint, &point), AXValueGetValue(s as! AXValue, .cgSize, &size) else { return nil }
    return CGRect(origin: point, size: size)
}

struct NativeWindow {
    let id: Int, pid: pid_t, bundle: String, title: String, bounds: CGRect, z: Int, layer: Int
    let processStart: String
    var json: [String: Any] {
        ["id": id, "pid": pid, "bundle_id": bundle, "title": title,
         "x": Int(bounds.minX), "y": Int(bounds.minY), "w": Int(bounds.width), "h": Int(bounds.height),
         "z": z, "process_start": processStart, "layer": layer == 0 ? "normal" : "other", "owner": NSNull()]
    }
}

enum AXDesktop {
    static func windows() -> [NativeWindow] {
        let rows = CGWindowListCopyWindowInfo([.optionOnScreenOnly, .excludeDesktopElements], kCGNullWindowID) as? [[String: Any]] ?? []
        return rows.enumerated().compactMap { z, row in
            guard let id = row[kCGWindowNumber as String] as? Int,
                  let pid = row[kCGWindowOwnerPID as String] as? Int32,
                  let bounds = row[kCGWindowBounds as String] as? NSDictionary,
                  let rect = CGRect(dictionaryRepresentation: bounds), rect.width > 0, rect.height > 0,
                  (row[kCGWindowAlpha as String] as? Double ?? 1) > 0,
                  pid != getpid() else { return nil }
            let app = NSRunningApplication(processIdentifier: pid)
            return NativeWindow(id: id, pid: pid, bundle: app?.bundleIdentifier ?? "",
                                title: row[kCGWindowName as String] as? String ?? "", bounds: rect, z: z,
                                layer: row[kCGWindowLayer as String] as? Int ?? -1,
                                processStart: app?.launchDate.map { String($0.timeIntervalSinceReferenceDate.bitPattern) } ?? "")
        }
    }
    static func window(id: Int) throws -> NativeWindow {
        guard let w = windows().first(where: { $0.id == id }) else { throw HelperFailure("not_found", "window is no longer visible") }
        return w
    }
    static func matchingWindow(_ element: AXUIElement) -> NativeWindow? {
        let window = axElement(element, kAXWindowAttribute) ?? element
        var pid: pid_t = 0; AXUIElementGetPid(window, &pid)
        guard let rect = axRect(window) else { return nil }
        let candidates = windows().filter {
            $0.pid == pid && abs($0.bounds.minX - rect.minX) <= 2 && abs($0.bounds.minY - rect.minY) <= 2
            && abs($0.bounds.width - rect.width) <= 2 && abs($0.bounds.height - rect.height) <= 2
        }
        // Do not guess a window ID from a title; duplicate browser instances are common.
        return candidates.count == 1 ? candidates[0] : nil
    }
    static func windowElement(_ w: NativeWindow) -> AXUIElement? {
        let app = AXUIElementCreateApplication(w.pid)
        AXUIElementSetMessagingTimeout(app, 0.3)
        // Best-effort observation setup, adapted from iFurySt/open-computer-use, MIT, Copyright (c) 2026 Leo.
        for attribute in ["AXManualAccessibility", "AXEnhancedUserInterface"] {
            if axValue(app, attribute) as? Bool != true {
                AXUIElementSetAttributeValue(app, attribute as CFString, kCFBooleanTrue)
            }
        }
        let windows = axValue(app, kAXWindowsAttribute) as? [AXUIElement] ?? []
        return windows.first { matchingWindow($0)?.id == w.id }
    }
    static func focus() -> AXUIElement? {
        axElement(AXUIElementCreateSystemWide(), kAXFocusedUIElementAttribute)
    }
    static func focusedPID() throws -> pid_t {
        guard let element = focus(), let w = matchingWindow(element),
              NSWorkspace.shared.frontmostApplication?.processIdentifier == w.pid else {
            throw HelperFailure("not_found", "cannot bind keyboard focus to a visible window")
        }
        return w.pid
    }
    static func element(at point: CGPoint) -> AXUIElement? {
        var element: AXUIElement?
        guard AXUIElementCopyElementAtPosition(AXUIElementCreateSystemWide(), Float(point.x), Float(point.y), &element) == .success else { return nil }
        return element
    }
    static func describe(_ element: AXUIElement, window: NativeWindow? = nil) -> [String: Any]? {
        guard let rect = axRect(element), let w = window ?? matchingWindow(element) else { return nil }
        let role = axString(element, kAXRoleAttribute)
        let subrole = axString(element, kAXSubroleAttribute)
        let label = [kAXTitleAttribute, kAXDescriptionAttribute, kAXHelpAttribute].map { axString(element, $0) }.first { !$0.isEmpty } ?? ""
        let editable = [kAXTextFieldRole, kAXTextAreaRole, kAXComboBoxRole].contains(role)
        let identifier = axString(element, kAXIdentifierAttribute)
        // Unknown location fields stay unknown (judge requires preparation).
        let address = editable && ["address and search bar", "地址和搜索栏", "地址栏和搜索栏", "omnibox"].contains(label.lowercased())
            || (editable && identifier == "omnibox")
        let defaultButton = axElement(axElement(element, kAXWindowAttribute) ?? element, kAXDefaultButtonAttribute)
        return ["role": subrole == "AXSearchField" ? "searchfield" : role.replacingOccurrences(of: "AX", with: "").lowercased(),
                "label": label, "x": Int(rect.minX), "y": Int(rect.minY), "w": Int(rect.width), "h": Int(rect.height),
                "window_id": w.id, "identity": String(CFHash(element)), "editable": editable && subrole != "AXSecureTextField",
                "multiline": role == kAXTextAreaRole, "default_button": defaultButton.map { CFEqual($0, element) } ?? false,
                "address_bar": address, "value": subrole == "AXSecureTextField" ? "" : axString(element, kAXValueAttribute)]
    }
    static func walk(_ root: AXUIElement, max: Int) -> [AXUIElement] {
        var result: [AXUIElement] = [], stack: [(AXUIElement, Int)] = [(root, 0)]
        var seen = Set<CFHashCode>()
        while let (node, depth) = stack.popLast(), result.count < max {
            guard depth <= 40, seen.insert(CFHash(node)).inserted else { continue }
            result.append(node)
            let children = axValue(node, kAXChildrenAttribute) as? [AXUIElement] ?? []
            stack.append(contentsOf: children.prefix(1000).reversed().map { ($0, depth + 1) })
        }
        return result
    }
    struct FilePanel {
        let kind: String
        let window: NativeWindow
        let element: AXUIElement
        var json: [String: Any] {
            ["kind": kind, "window_id": window.id, "owner": window.id, "identity": String(CFHash(element))]
        }
    }

    static func panel() -> FilePanel? {
        guard let focus = focus(), let w = matchingWindow(focus), let root = windowElement(w) else { return nil }
        let nodes = walk(root, max: 600)
        let dialogs = nodes.filter {
            ["AXDialog", "AXSystemDialog"].contains(axString($0, kAXSubroleAttribute))
                || axString($0, kAXRoleAttribute) == kAXSheetRole
        }
        for dialog in dialogs {
            let contents = walk(dialog, max: 600)
            let ids = Set(contents.map { axString($0, kAXIdentifierAttribute) })
            if ids.contains("save-panel") || ids.contains("NSSavePanel") {
                return FilePanel(kind: "save", window: w, element: dialog)
            }
            if ids.contains("open-panel") || ids.contains("NSOpenPanel") {
                return FilePanel(kind: "open", window: w, element: dialog)
            }
            guard contents.contains(where: { ["AXBrowser", "AXOutline"].contains(axString($0, kAXRoleAttribute)) })
            else { continue }
            let labels = Set(contents.filter { axString($0, kAXRoleAttribute) == kAXButtonRole }
                .map { axString($0, kAXTitleAttribute) })
            if labels.contains("Save") || labels.contains("存储") || labels.contains("保存") {
                return FilePanel(kind: "save", window: w, element: dialog)
            }
            if labels.contains("Open") || labels.contains("打开") {
                return FilePanel(kind: "open", window: w, element: dialog)
            }
        }
        return nil
    }
    struct DocumentBinding {
        let element: AXUIElement
        let attribute: String

        func read() -> String? {
            let value = axValue(element, attribute)
            let text = (value as? URL)?.absoluteString ?? (value as? String)
            guard let text, let url = URLComponents(string: text), let scheme = url.scheme,
                  !scheme.isEmpty else { return nil }
            if ["http", "https"].contains(scheme.lowercased()), url.host?.isEmpty != false { return nil }
            return text
        }
    }

    static func documentBinding(_ id: Int) throws -> DocumentBinding? {
        let w = try window(id: id)
        guard let root = windowElement(w) else { return nil }
        let doc = DocumentBinding(element: root, attribute: kAXDocumentAttribute)
        if doc.read() != nil { return doc }
        if let area = walk(root, max: 1200).first(where: { axString($0, kAXRoleAttribute) == "AXWebArea" }) {
            let doc = DocumentBinding(element: area, attribute: "AXURL")
            if doc.read() != nil { return doc }
        }
        if ["com.google.Chrome", "com.google.Chrome.beta"].contains(w.bundle) {
            throw HelperFailure("not_found", "bound document URL unavailable")
        }
        return nil
    }

    static func browserURL(_ id: Int) throws -> String? {
        try documentBinding(id)?.read()
    }
}
