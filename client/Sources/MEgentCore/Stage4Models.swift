import Foundation

public struct BrowserWindowChoice: Stage5Record, Identifiable {
    public let id: String
    public let title: String
    public let bundleId: String
}

/// The one window every task uses in existing-browser mode. `visible` is false while it is
/// minimized or on another desktop.
public struct BrowserWindowShare: Stage5Record, Equatable {
    public let title: String
    public let visible: Bool
    public init(title: String, visible: Bool) { self.title = title; self.visible = visible }
}

public struct BrowserSharing: Stage5Record {
    public let windows: [BrowserWindowChoice]
    public let shared: BrowserWindowShare?
}

public struct ComputerStatus: Equatable, Sendable {
    public let enabled: Bool
    public let state: String
    public let taskId: String?
    public let taskTitle: String?
    public let pendingCard: Bool
    public let never: [String]
    public let browserMode: String

    public init(
        enabled: Bool,
        state: String,
        taskId: String?,
        taskTitle: String?,
        pendingCard: Bool,
        never: [String] = [],
        browserMode: String = "isolated"
    ) {
        self.enabled = enabled
        self.state = state
        self.taskId = taskId
        self.taskTitle = taskTitle
        self.pendingCard = pendingCard
        self.never = never
        self.browserMode = browserMode
    }

    public init(_ d: [String: JSONValue]) {
        self.enabled = d["enabled"]?.boolValue ?? false
        self.state = d["state"]?.stringValue ?? "free"
        self.taskId = d["task_id"]?.stringValue
        self.taskTitle = d["task_title"]?.stringValue
        self.pendingCard = d["pending_card"]?.boolValue ?? false
        self.never = (d["never"]?.arrayValue ?? []).compactMap(\.stringValue)
        self.browserMode = d["browser_mode"]?.stringValue ?? "isolated"
    }

    public init(_ v: JSONValue) {
        self.init(v.objectValue ?? [:])
    }
}

public struct ComputerApp: Equatable, Sendable, Identifiable {
    public var id: String { bundleId }
    public var bundleId: String
    public var name: String
    public var drawers: [String]

    public init(bundleId: String, name: String, drawers: [String]) {
        self.bundleId = bundleId
        self.name = name
        self.drawers = drawers
    }

    public init?(_ v: JSONValue) {
        guard let d = v.objectValue,
              let bid = d["bundle_id"]?.stringValue, !bid.isEmpty,
              let name = d["name"]?.stringValue, !name.isEmpty
        else { return nil }
        let drawers = (d["drawers"]?.arrayValue ?? []).compactMap(\.stringValue)
        guard !drawers.isEmpty else { return nil }
        self.bundleId = bid
        self.name = name
        self.drawers = drawers
    }

    public func toJSON() -> JSONValue {
        .object([
            "bundle_id": .string(bundleId),
            "name": .string(name),
            "drawers": .array(drawers.map { .string($0) }),
        ])
    }
}

public struct SetBrowserResult: Equatable, Sendable {
    public let ok: Bool
    public let problems: [String]

    public init(ok: Bool, problems: [String]) {
        self.ok = ok
        self.problems = problems
    }

    public init(_ d: [String: JSONValue]) {
        self.ok = d["ok"]?.boolValue ?? false
        self.problems = (d["problems"]?.arrayValue ?? []).compactMap(\.stringValue)
    }

    public init(_ v: JSONValue) {
        self.init(v.objectValue ?? [:])
    }
}

/// A conversation removed from the sidebar list (archived; its data is kept).
public struct DeletedConversation: Stage5Record, Identifiable, Equatable {
    public let id: String
    public let kind: String
    public let title: String
    public let deletedAt: String
    public let lastAt: String?
}

public struct StorageParts: Stage5Record, Equatable {
    public let chats: Int64
    public let taskFiles: Int64
    public let delivered: Int64
    public let snapshots: Int64
    public let backups: Int64
    public let other: Int64
    public let total: Int64
}

public struct StorageUsage: Stage5Record, Equatable {
    public let usage: StorageParts
    public let cleanableTasks: Int
    public let cleanDays: Int
    public let backupKeep: Int
}

public struct StorageCleanResult: Stage5Record, Equatable {
    public let tasks: Int
    public let backups: Int
    public let freed: Int64
}
