import Foundation

public struct LedgerItem: Identifiable, Sendable, Equatable {
    public let id: Int
    public let kind: String
    public let taskId: String
    public let drawer: String?
    public let status: String
    public let at: String
    public let summary: String
    public let cardId: String?

    public init?(_ json: JSONValue) {
        guard let id = json["id"]?.intValue,
              let kind = json["kind"]?.stringValue,
              let taskId = json["task_id"]?.stringValue,
              let status = json["status"]?.stringValue,
              let at = json["at"]?.stringValue,
              let summary = json["summary"]?.stringValue else { return nil }
        self.id = id
        self.kind = kind
        self.taskId = taskId
        drawer = json["drawer"]?.stringValue
        self.status = status
        self.at = at
        self.summary = summary
        cardId = json["card_id"]?.stringValue
    }
}

public struct ApprovalRecord: Sendable, Equatable {
    public let cardId: String
    public let status: String
    public let decidedVia: String?
    public let approvedAt: String?
    public let voidReason: String?

    public init?(_ json: JSONValue) {
        guard let cardId = json["card_id"]?.stringValue,
              let status = json["status"]?.stringValue else { return nil }
        self.cardId = cardId
        self.status = status
        decidedVia = json["decided_via"]?.stringValue
        approvedAt = json["approved_at"]?.stringValue
        voidReason = json["void_reason"]?.stringValue
    }
}

public struct ActionDetail: Identifiable, Sendable, Equatable {
    public let id: Int
    public let kind: String
    public let taskId: String?
    public let drawer: String?
    public let status: String
    public let at: String?
    public let summary: String?
    public let cardId: String?
    public let content: JSONValue
    public let approvals: [ApprovalRecord]
    public let receipt: String?

    public init?(_ json: JSONValue) {
        guard let id = json["id"]?.intValue,
              let kind = json["kind"]?.stringValue,
              let status = json["status"]?.stringValue,
              let content = json["content"],
              let rawApprovals = json["approvals"]?.arrayValue else { return nil }
        let approvals = rawApprovals.compactMap(ApprovalRecord.init)
        guard approvals.count == rawApprovals.count else { return nil }
        self.id = id
        self.kind = kind
        taskId = json["task_id"]?.stringValue
        drawer = json["drawer"]?.stringValue
        self.status = status
        at = json["at"]?.stringValue
        summary = json["summary"]?.stringValue
        cardId = json["card_id"]?.stringValue
        self.content = content
        self.approvals = approvals
        receipt = json["receipt"]?.stringValue
    }
}

public struct WritebackSkipped: Sendable, Equatable, Hashable {
    public let to: String
    public let why: String

    public init(to: String, why: String) {
        self.to = to
        self.why = why
    }

    public init?(_ json: JSONValue) {
        guard let to = json["to"]?.stringValue, let why = json["why"]?.stringValue else { return nil }
        self.to = to
        self.why = why
    }
}

public struct WritebackUndoResult: Sendable, Equatable {
    public let restored: [String]
    public let skipped: [WritebackSkipped]

    public init?(_ json: JSONValue) {
        guard let rawRestored = json["restored"]?.arrayValue,
              let rawSkipped = json["skipped"]?.arrayValue else { return nil }
        let restored = rawRestored.compactMap(\.stringValue)
        let skipped = rawSkipped.compactMap(WritebackSkipped.init)
        guard restored.count == rawRestored.count, skipped.count == rawSkipped.count else { return nil }
        self.restored = restored
        self.skipped = skipped
    }
}

public struct LetGoItem: Identifiable, Sendable, Equatable {
    public let id: String
    public let drawer: String
    public let scene: String
    public let status: String
    public let decidedAt: String?

    public init?(_ json: JSONValue) {
        guard let id = json["id"]?.stringValue,
              let drawer = json["drawer"]?.stringValue,
              let scene = json["scene"]?.stringValue,
              let status = json["status"]?.stringValue else { return nil }
        self.id = id
        self.drawer = drawer
        self.scene = scene
        self.status = status
        decidedAt = json["decided_at"]?.stringValue
    }
}

public struct ConnectorSecret: Identifiable, Sendable, Equatable {
    public var id: String { name }
    public let name: String
    public let description: String
    public let required: Bool
    public let filled: Bool

    public init?(_ json: JSONValue) {
        guard let name = json["name"]?.stringValue,
              let description = json["description"]?.stringValue,
              let required = json["required"]?.boolValue,
              let filled = json["filled"]?.boolValue else { return nil }
        self.name = name
        self.description = description
        self.required = required
        self.filled = filled
    }
}

public struct ConnectorFunction: Identifiable, Sendable, Equatable {
    public var id: String { name }
    public let name: String
    public let description: String
    public let suggestedTier: Int
    public let tier: Int?
    public let floor: Int

    public init?(_ json: JSONValue) {
        guard let name = json["name"]?.stringValue,
              let description = json["description"]?.stringValue,
              let suggestedTier = json["suggested_tier"]?.intValue,
              let floor = json["floor"]?.intValue else { return nil }
        self.name = name
        self.description = description
        self.suggestedTier = suggestedTier
        tier = json["tier"]?.intValue
        self.floor = floor
    }
}

public struct ConnectorItem: Identifiable, Sendable, Equatable {
    public let id: String
    public let title: String
    public let name: String
    public let source: String
    public let package: String
    public let version: String
    public let drawer: String
    public let status: String
    public let secrets: [ConnectorSecret]
    public let functions: [ConnectorFunction]

    public init?(_ json: JSONValue) {
        guard let id = json["id"]?.stringValue,
              let title = json["title"]?.stringValue,
              let name = json["name"]?.stringValue,
              let source = json["source"]?.stringValue,
              let package = json["package"]?.stringValue,
              let version = json["version"]?.stringValue,
              let drawer = json["drawer"]?.stringValue,
              let status = json["status"]?.stringValue,
              let rawSecrets = json["secrets"]?.arrayValue,
              let rawFunctions = json["functions"]?.arrayValue else { return nil }
        let secrets = rawSecrets.compactMap(ConnectorSecret.init)
        let functions = rawFunctions.compactMap(ConnectorFunction.init)
        guard secrets.count == rawSecrets.count, functions.count == rawFunctions.count else { return nil }
        self.id = id
        self.title = title
        self.name = name
        self.source = source
        self.package = package
        self.version = version
        self.drawer = drawer
        self.status = status
        self.secrets = secrets
        self.functions = functions
    }
}

public struct WeeklyRunSummary: Identifiable, Sendable, Equatable {
    public var id: String { "\(drawer):\(week)" }
    public let drawer: String
    public let week: String
    public let status: String
    public let counts: [String: Int]
    public let finishedAt: String?

    public init?(_ json: JSONValue) {
        guard let drawer = json["drawer"]?.stringValue,
              let week = json["week"]?.stringValue,
              let status = json["status"]?.stringValue else { return nil }
        var decodedCounts: [String: Int] = [:]
        if let rawCounts = json["counts"]?.objectValue {
            for (k, v) in rawCounts {
                if let n = v.intValue { decodedCounts[k] = n }
            }
        }
        self.drawer = drawer
        self.week = week
        self.status = status
        counts = decodedCounts
        finishedAt = json["finished_at"]?.stringValue
    }
}

public struct WeeklyChangeItem: Identifiable, Sendable, Equatable {
    public let id: Int
    public let n: Int
    public let text: String
    public let undone: Bool

    public init?(_ json: JSONValue) {
        guard let id = json["id"]?.intValue,
              let n = json["n"]?.intValue,
              let text = json["text"]?.stringValue,
              let undone = json["undone"]?.boolValue else { return nil }
        self.id = id
        self.n = n
        self.text = text
        self.undone = undone
    }
}

public struct WeeklyLast: Sendable, Equatable {
    public let runs: [WeeklyRunSummary]
    public let changes: [WeeklyChangeItem]
    public let cards: [CardModel]

    public init?(_ json: JSONValue) {
        guard let rawRuns = json["runs"]?.arrayValue,
              let rawChanges = json["changes"]?.arrayValue,
              let rawCards = json["cards"]?.arrayValue else { return nil }
        let runs = rawRuns.compactMap(WeeklyRunSummary.init)
        let changes = rawChanges.compactMap(WeeklyChangeItem.init)
        let cards = rawCards.compactMap(CardModel.init)
        guard runs.count == rawRuns.count, changes.count == rawChanges.count, cards.count == rawCards.count else {
            return nil
        }
        self.runs = runs
        self.changes = changes
        self.cards = cards
    }
}
