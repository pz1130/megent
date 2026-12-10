import Foundation

private func promptArray<T>(_ value: JSONValue?, _ parse: (JSONValue) -> T?) -> [T]? {
    guard let rows = value?.arrayValue else { return nil }
    let parsed = rows.compactMap(parse)
    return parsed.count == rows.count ? parsed : nil
}

public struct PromptRow: Sendable, Equatable, Identifiable {
    public let id: String
    public let title: String
    public let edited: Bool
    public let defaultUpdated: Bool
    public let notice: Bool

    public init?(_ json: JSONValue) {
        guard let id = json["item_id"]?.stringValue,
              let title = json["title"]?.stringValue,
              let edited = json["edited"]?.boolValue,
              let defaultUpdated = json["default_updated"]?.boolValue,
              let notice = json["notice"]?.boolValue else { return nil }
        self.id = id
        self.title = title
        self.edited = edited
        self.defaultUpdated = defaultUpdated
        self.notice = notice
    }
}

public struct PromptSection: Sendable, Equatable, Identifiable {
    public let id: String
    public let title: String
    public let items: [PromptRow]

    public init?(_ json: JSONValue) {
        guard let id = json["id"]?.stringValue,
              let title = json["title"]?.stringValue,
              let items = promptArray(json["items"], PromptRow.init) else { return nil }
        self.id = id
        self.title = title
        self.items = items
    }
}

public struct PromptGroup: Sendable, Equatable, Identifiable {
    public let id: String
    public let title: String
    public let sections: [PromptSection]

    public init?(_ json: JSONValue) {
        guard let id = json["id"]?.stringValue,
              let title = json["title"]?.stringValue,
              let sections = promptArray(json["sections"], PromptSection.init) else { return nil }
        self.id = id
        self.title = title
        self.sections = sections
    }
}

public struct PromptTaskStatus: Sendable, Equatable {
    public let current: String
    public let latest: String
    public let state: String
    public let stateText: String
    public let noteText: String?
    public let usedSets: [String]

    public init?(_ json: JSONValue) {
        guard let current = json["current"]?.stringValue,
              let latest = json["latest"]?.stringValue,
              let state = json["state"]?.stringValue,
              let stateText = json["state_text"]?.stringValue,
              let usedSets = promptArray(json["used_sets"], { $0["version"]?.stringValue }) else { return nil }
        self.current = current
        self.latest = latest
        self.state = state
        self.stateText = stateText
        self.noteText = json["note_text"]?.stringValue
        self.usedSets = usedSets
    }
}

public struct PromptList: Sendable, Equatable {
    public let groups: [PromptGroup]
    public let task: PromptTaskStatus

    public init?(_ json: JSONValue) {
        guard let groups = promptArray(json["groups"], PromptGroup.init),
              let task = json["task"].flatMap(PromptTaskStatus.init) else { return nil }
        self.groups = groups
        self.task = task
    }
}

public struct PromptPart: Sendable, Equatable, Identifiable {
    public var id: String { name }
    public let name: String
    public let text: String
    public let placeholders: [String]

    public init?(_ json: JSONValue) {
        guard let name = json["name"]?.stringValue,
              let text = json["text"]?.stringValue,
              let placeholders = promptArray(json["placeholders"], {$0.stringValue}) else { return nil }
        self.name = name
        self.text = text
        self.placeholders = placeholders
    }
}

public struct PromptVersionRow: Sendable, Equatable, Identifiable {
    public var id: String { version }
    public let version: String
    public let createdAt: String?
    public let isDefault: Bool
    public let active: Bool

    public init?(_ json: JSONValue) {
        guard let version = json["version"]?.stringValue,
              let isDefault = json["is_default"]?.boolValue,
              let active = json["active"]?.boolValue else { return nil }
        self.version = version
        self.createdAt = json["created_at"]?.stringValue
        self.isDefault = isDefault
        self.active = active
    }
}

public struct PromptDetail: Sendable, Equatable {
    public let itemId: String
    public let kind: String
    public let style: String
    public let title: String
    public let desc: String
    public let parts: [PromptPart]
    public let version: String
    public let editingVersion: String
    public let activeVersion: String
    public let defaultVersion: String
    public let defaultUpdated: Bool
    public let noticeText: String?
    public let saveWarning: String?
    public let history: [PromptVersionRow]

    public init?(_ json: JSONValue) {
        guard let itemId = json["item_id"]?.stringValue,
              let kind = json["kind"]?.stringValue,
              let style = json["style"]?.stringValue,
              let title = json["title"]?.stringValue,
              let desc = json["desc"]?.stringValue,
              let parts = promptArray(json["parts"], PromptPart.init),
              let version = json["version"]?.stringValue,
              let editingVersion = json["editing_version"]?.stringValue,
              let activeVersion = json["active_version"]?.stringValue,
              let defaultVersion = json["default_version"]?.stringValue,
              let defaultUpdated = json["default_updated"]?.boolValue,
              let history = promptArray(json["history"], PromptVersionRow.init) else { return nil }
        self.itemId = itemId
        self.kind = kind
        self.style = style
        self.title = title
        self.desc = desc
        self.parts = parts
        self.version = version
        self.editingVersion = editingVersion
        self.activeVersion = activeVersion
        self.defaultVersion = defaultVersion
        self.defaultUpdated = defaultUpdated
        self.noticeText = json["notice_text"]?.stringValue
        self.saveWarning = json["save_warning"]?.stringValue
        self.history = history
    }
}

public struct PromptPartError: Sendable, Equatable {
    public let part: String
    public let missing: [String]
    public let extra: [String]
    public let syntax: Bool
    public let empty: Bool
    public let tooLong: Bool

    public init?(_ json: JSONValue) {
        guard let part = json["part"]?.stringValue,
              let missing = promptArray(json["missing"], {$0.stringValue}),
              let extra = promptArray(json["extra"], {$0.stringValue}),
              let syntax = json["syntax"]?.boolValue,
              let empty = json["empty"]?.boolValue,
              let tooLong = json["too_long"]?.boolValue else { return nil }
        self.part = part
        self.missing = missing
        self.extra = extra
        self.syntax = syntax
        self.empty = empty
        self.tooLong = tooLong
    }
}

public enum PromptSaveResult: Equatable, Sendable {
    case saved(version: String)
    case conflict
    case invalid([PromptPartError])
    case failed
}
