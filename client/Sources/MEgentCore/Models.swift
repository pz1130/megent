import Foundation

public struct CopyMeStatus: Sendable, Equatable {
    public let active: Bool
    public let personaId: String?

    public init?(_ json: JSONValue) {
        guard let active = json["active"]?.boolValue else { return nil }
        self.active = active
        self.personaId = json["persona_id"]?.stringValue
    }
}

public struct ImportStatus: Sendable, Equatable {
    public let runId: String
    public let state: String
    public let text: String

    public init(runId: String, state: String, text: String) {
        self.runId = runId
        self.state = state
        self.text = text
    }

    public init?(_ json: JSONValue) {
        guard let runId = json["run_id"]?.stringValue, let state = json["state"]?.stringValue,
              let text = json["text"]?.stringValue else { return nil }
        self.init(runId: runId, state: state, text: text)
    }

    /// The control service is working on the import (reading files, trying, distilling, drafting), as opposed
    /// to waiting for you to confirm sources or click a card. Same set as ACTIVE_STATES in distill/pipeline.py.
    public var isActive: Bool { Self.activeStates.contains(state) }
    static let activeStates: Set<String> = ["parsing", "trial", "full", "drafting"]
}

public struct InventorySource: Identifiable, Sendable, Equatable {
    public let id: Int
    public let name: String
    public let kind: String
    public let part: String
    public let blocks: [String]
    public let fileCount: Int
    public let bytes: Int
    public let estimate: String
    public let defaultSelected: Bool
    public let unselectedReason: String?
    public let defaultDrawer: String

    public init?(_ json: JSONValue) {
        guard let id = json["no"]?.intValue, let name = json["name"]?.stringValue,
              let kind = json["kind"]?.stringValue, let part = json["part"]?.stringValue,
              let rawBlocks = json["blocks"]?.arrayValue, let fileCount = json["file_count"]?.intValue,
              let bytes = json["bytes"]?.intValue, let estimate = json["estimate"]?.stringValue,
              let defaultSelected = json["default_selected"]?.boolValue,
              let defaultDrawer = json["default_drawer"]?.stringValue,
              ["work", "personal"].contains(defaultDrawer), fileCount >= 0, bytes >= 0 else { return nil }
        let blocks = rawBlocks.compactMap(\.stringValue)
        guard blocks.count == rawBlocks.count else { return nil }
        self.id = id
        self.name = name
        self.kind = kind
        self.part = part
        self.blocks = blocks
        self.fileCount = fileCount
        self.bytes = bytes
        self.estimate = estimate
        self.defaultSelected = defaultSelected
        self.unselectedReason = json["unselected_reason"]?.stringValue
        self.defaultDrawer = defaultDrawer
    }
}

/// 导入页"要读的文件夹"里的一项：你自己加的文件夹，这次盘点读到几个文件、有没有读不到。
public struct ImportFolder: Sendable, Hashable, Identifiable {
    public let path: String
    public let problem: String?      // nil | "denied" | "missing" | "not_dir"
    public let fileCount: Int
    public var id: String { path }

    public init?(_ json: JSONValue) {
        guard let path = json["path"]?.stringValue, let count = json["file_count"]?.intValue else { return nil }
        self.path = path
        self.problem = json["problem"]?.stringValue
        self.fileCount = count
    }
}

public struct Inventory: Sendable {
    public let runId: String
    public let sources: [InventorySource]
    public let totalEstimate: String
    public let folders: [ImportFolder]
    /// 后台用的 Python：读不到文件夹时提示把它加进"完全磁盘访问权限"
    public let python: String?

    public init?(_ json: JSONValue) {
        guard let runId = json["run_id"]?.stringValue, let raw = json["sources"]?.arrayValue,
              let totalEstimate = json["total_estimate"]?.stringValue else { return nil }
        let sources = raw.compactMap(InventorySource.init)
        guard sources.count == raw.count, Set(sources.map(\.id)).count == sources.count else { return nil }
        self.runId = runId
        self.sources = sources
        self.totalEstimate = totalEstimate
        self.folders = (json["folders"]?.arrayValue ?? []).compactMap(ImportFolder.init)
        self.python = json["python"]?.stringValue
    }
}

public struct ImportFinding: Sendable, Hashable {
    public let path: String
    public let location: String
    public let kind: String

    public init?(_ json: JSONValue) {
        guard let path = json["rel_path"]?.stringValue, let location = json["loc"]?.stringValue,
              let kind = json["kind"]?.stringValue else { return nil }
        self.path = path
        self.location = location
        self.kind = kind
    }
}

public struct CardOptionModel: Sendable, Hashable {
    public let id: String
    public let label: String

    public init?(_ json: JSONValue) {
        guard let id = json["id"]?.stringValue, let label = json["label"]?.stringValue else { return nil }
        self.id = id; self.label = label
    }
}

public struct CardModel: Identifiable, Sendable, Equatable {
    public let id: String                // card_id
    public let kind: String
    public let taskId: String?
    public let prompt: String
    public let options: [CardOptionModel]
    public let status: String
    public let freeText: Bool
    public let actionId: Int?
    public let examples: [String]?
    /// 打字卡预填的文字（例如「修改」习惯时原来的说法）
    public let draft: String?

    public init?(_ json: JSONValue) {
        guard let id = json["card_id"]?.stringValue, let kind = json["kind"]?.stringValue,
              let prompt = json["prompt"]?.stringValue, let rawOptions = json["options"]?.arrayValue,
              let status = json["status"]?.stringValue else { return nil }
        let options = rawOptions.compactMap(CardOptionModel.init)
        guard options.count == rawOptions.count else { return nil }
        switch json["task_id"] {
        case .string(let t)?: taskId = t
        case .null?, nil: taskId = nil
        default: return nil
        }
        switch json["examples"] {
        case .array(let raw)?:
            let decoded = raw.compactMap(\.stringValue)
            guard decoded.count == raw.count else { return nil }
            examples = decoded
        case .null?, nil:
            examples = nil
        default:
            return nil
        }
        self.id = id; self.kind = kind; self.prompt = prompt; self.options = options; self.status = status
        freeText = json["free_text"]?.boolValue ?? false
        actionId = json["action_id"]?.intValue
        draft = json["draft"]?.stringValue
    }
}

public struct RecentTask: Identifiable, Sendable, Equatable {
    public let id: String
    public let title: String
    public let status: String

    public init?(_ json: JSONValue) {
        guard let id = json["task_id"]?.stringValue, let title = json["title"]?.stringValue,
              let status = json["status"]?.stringValue else { return nil }
        self.id = id
        self.title = title
        self.status = status
    }
}

public struct HealthProblem: Sendable, Equatable {
    /// Which kind of problem, e.g. "health.model_unreachable": the client picks a button by it.
    public let textKey: String
    public let text: String

    /// Problems the user fixes in Settings → Models.
    public var opensModelSettings: Bool {
        textKey.hasPrefix("health.model_") || ["health.models_unset", "health.key_missing",
                                                "health.provider_missing"].contains(textKey)
    }

    /// The first sentence (what is wrong) and the rest (what to do), for a bold line and a quiet one.
    /// Splits at "。" or ". " (not at the dots of a host name like api.example.com).
    public var headline: (title: String, detail: String) {
        let stops = [text.range(of: "。"), text.range(of: ". ")].compactMap { $0 }
        guard let stop = stops.min(by: { $0.lowerBound < $1.lowerBound }) else { return (text, "") }
        let title = String(text[..<stop.lowerBound]).trimmingCharacters(in: .whitespaces)
        let rest = String(text[stop.upperBound...]).trimmingCharacters(in: .whitespaces)
        return rest.isEmpty ? (title, "") : (title, rest)
    }

    public init(textKey: String, text: String) {
        self.textKey = textKey
        self.text = text
    }
}

public struct Health: Sendable, Equatable {
    public let ok: Bool
    public let items: [HealthProblem]
    public var problems: [String] { items.map(\.text) }

    public init?(_ json: JSONValue) {
        guard let ok = json["ok"]?.boolValue, let raw = json["problems"]?.arrayValue else { return nil }
        let items = raw.compactMap { p in
            p["text"]?.stringValue.map { HealthProblem(textKey: p["text_key"]?.stringValue ?? "", text: $0) }
        }
        guard items.count == raw.count else { return nil }
        self.ok = ok; self.items = items
    }
}

/// 时间线上的一条：字段照控制服务的 chat_items（推送和 chat.list 一样）。
public struct TimelineItem: Identifiable, Sendable, Equatable {
    public let id: String                // "<who>:<id>" or a server-issued string key
    public let who: String
    public let kind: String?
    public let text: String
    public let card: CardModel?
    public let files: [String]
    public let outgoingFileId: Int?
    public let outgoingId: Int?
    public let createdAt: String
    public let isBindingPrompt: Bool
    public let taskId: String?
    public let conversation: String
    public let routedTitle: String?
    public let routedNew: Bool

    public init?(_ json: JSONValue) {
        guard let createdAt = json["created_at"]?.stringValue,
              let id = ClientStore.key(json) else { return nil }
        self.id = id
        self.createdAt = createdAt
        taskId = json["task_id"]?.stringValue
        conversation = json["conversation"]?.stringValue ?? ""
        kind = json["kind"]?.stringValue

        if kind == "routed" {
            guard let title = json["title"]?.stringValue, let isNew = json["new"]?.boolValue else { return nil }
            routedTitle = title
            routedNew = isNew
            who = "routed"
            text = ""
            card = nil
            files = []
            outgoingFileId = nil
            outgoingId = nil
            isBindingPrompt = false
            return
        }

        guard let who = json["who"]?.stringValue, let text = json["text"]?.stringValue,
              let rawFiles = json["files"]?.arrayValue else { return nil }
        let files = rawFiles.compactMap(\.stringValue)
        guard files.count == rawFiles.count else { return nil }
        switch json["card"] {
        case .null?, nil: card = nil
        case let c?:
            guard let model = CardModel(c) else { return nil }
            card = model
        }
        self.who = who; self.text = text; self.files = files
        routedTitle = nil
        routedNew = false
        isBindingPrompt = who == "it" && json["body"]?["text_key"]?.stringValue == "binding.started"
        outgoingId = who == "it" ? json["id"]?.intValue : nil
        outgoingFileId = kind == "file" ? outgoingId : nil
    }
}

public typealias ChatItem = TimelineItem
