import Foundation

/// Compares only fields that make up the caller's selected target. Values come
/// from the same native observations as the JSON returned to the controller.
public enum TargetMatch {
    public static func window(_ expected: [String: Any], _ observed: [String: Any], afterTyping: Bool = false) -> Bool {
        guard let start = expected["process_start"] as? String, !start.isEmpty else { return false }
        return fields(["id", "pid", "process_start", "bundle_id", "layer", "owner", "x", "y", "w", "h"] + (afterTyping ? [] : ["title"]),
                      expected, observed)
    }

    public static func element(_ expected: [String: Any]?, _ observed: [String: Any]?, afterTyping: Bool = false) -> Bool {
        guard let expected else { return observed == nil }
        guard let observed, let identity = expected["identity"] as? String, !identity.isEmpty else { return false }
        var keys = ["identity", "window_id", "role", "label", "x", "y", "w", "h",
                    "editable", "multiline", "default_button", "address_bar"]
        if !afterTyping { keys.append("value") }
        return fields(keys, expected, observed)
    }

    public static func panel(_ expected: [String: Any], _ observed: [String: Any]) -> Bool {
        guard let identity = expected["identity"] as? String, !identity.isEmpty else { return false }
        return fields(["identity", "kind", "window_id", "owner"], expected, observed)
    }

    private static func fields(_ keys: [String], _ expected: [String: Any], _ observed: [String: Any]) -> Bool {
        keys.allSatisfy { key in
            guard let value = expected[key] as? NSObject, let actual = observed[key] as? NSObject else { return false }
            return value.isEqual(actual)
        }
    }
}
