import Foundation

public protocol Stage5Record: Decodable, Sendable {}

public extension Stage5Record {
    init?(_ json: JSONValue) {
        let decoder = JSONDecoder()
        decoder.keyDecodingStrategy = .convertFromSnakeCase
        guard let data = try? JSONEncoder().encode(json),
              let value = try? decoder.decode(Self.self, from: data) else { return nil }
        self = value
    }
}

public struct ConnectorHeader: Stage5Record {
    public let name: String
    public let required: Bool
    public let filled: Bool
}

public struct ConnectorSecretV8: Stage5Record {
    public let name: String
    public let description: String
    public let required: Bool
    public let filled: Bool
}

public struct ConnectorFunctionV8: Stage5Record {
    public let name: String
    public let description: String
    public let suggestedTier: Int
    public let tier: Int?
    public let floor: Int
    public let enabled: Bool
    public let payment: Bool
}

public struct ConnectorItemV8: Stage5Record, Identifiable {
    public let id: String
    public let title: String
    public let name: String
    public let source: String
    public let package: String
    public let version: String
    public let drawer: String
    public let status: String
    public let secrets: [ConnectorSecretV8]
    public let functions: [ConnectorFunctionV8]
    public let kind: String
    public let addedBy: String
    public let taskId: String?
    public let origin: String
    public let url: String?
    public let auth: String
    public let enabled: Bool
    public let state: String
    public let running: Bool
    public let lastCalledAt: String?
    public let lastError: String?
    public let pasteView: JSONValue?
    public let headers: [ConnectorHeader]
    public let unofficial: Bool
    public let ownEnabled: Bool?
    public let plugins: [PluginLink]?
}

public struct ConnectorEvent: Stage5Record {
    public let at: String
    public let by: String
    public let event: String
    public let detail: JSONValue
}

public struct RegistryHit: Stage5Record {
    public let name: String
    public let title: String
    public let description: String
    public let version: String?
    public let source: String
    public let package: String?
    public let remoteUrl: String?
}

public struct LocalizedRef: Stage5Record {
    public let key: String
    public let params: [String:JSONValue]
}

public struct PastedSecret: Stage5Record {
    public let ref: String
    public let `where`: String
    public let label: String
    public let masked: String
}

public struct PastedItemView: Stage5Record {
    public let name: String
    public let kind: String
    public let package: String?
    public let version: String?
    public let bin: String?
    public let argv: [String]
    public let url: String?
    public let secrets: [PastedSecret]
    public let refused: LocalizedRef?
    public let warnings: [String]
}

public struct SkillItem: Stage5Record, Identifiable {
    public let id: String
    public let name: String
    public let description: String
    public let origin: String
    public let drawer: String
    public let enabled: Bool
    public let disabledReason: String?
    public let hasScripts: Bool
    public let scriptLangs: [String]
    public let lastUsedAt: String?
    public let useCount: Int
    public let ownEnabled: Bool?
    public let pluginId: String?
}

public struct SkillImportRow: Stage5Record, Identifiable {
    public let id: String
    public let source: String
    public let status: String
    public let url: String?
    public let error: String?
    public let kind: String?
}

public struct SkillExportRow: Stage5Record, Identifiable {
    public let id: String
    public let draftId: String?
    public let name: String
    public let drawer: String
    public let exportedAt: String
    public let canOpen: Bool
}

public struct SkillDraftRow: Stage5Record, Identifiable {
    public let id: String
    public let name: String
    public let status: String
    public let rootTask: String
    public let updatedAt: String
}

public struct ImportNeed: Stage5Record {
    public let what: String
    public let missing: Bool
}

public struct ImportWarning: Stage5Record {
    public let file: String?
    public let text: String
    public let why: String?
}

public struct ImportPack: Stage5Record {
    public let index: Int
    public let name: String
    public let description: String
    public let files: [String]
    public let hasScripts: Bool
    public let scriptLangs: [String]
    public let intro: String
    public let suspicious: [ImportWarning]
    public let needs: [ImportNeed]
    public let clash: Bool
}

public struct SkillImportReport: Stage5Record, Identifiable {
    public let error: String?
    public let id: String
    public let status: String
    public let url: String?
    public let packs: [ImportPack]
    public let scriptsNote: String?
}

public struct Replacement: Stage5Record {
    public let file: String
    public let original: String
    public let placeholder: String
    public let kind: String
}

public struct SkillDraftView: Stage5Record, Identifiable {
    public let id: String
    public let status: String
    public let name: String
    public let fromOthers: Int
    public let files: [String:String]
    public let scripts: [String]
    public let replacements: [Replacement]
    public let flagged: [ImportWarning]
    public let removed: [ImportWarning]
    public let error: String?
    public let expiresAt: String?
}

public struct SkillInventory: Stage5Record {
    public let items: [SkillItem]
    public let imports: [SkillImportRow]
    public let exports: [SkillExportRow]
    public let drafts: [SkillDraftRow]
}

public struct SkillUse: Stage5Record {
    public let taskId: String
    public let title: String?
    public let tool: String
    public let at: String
}

public struct SkillDetail: Stage5Record {
    public let skill: SkillItem
    public let files: [String:String?]
    public let truncated: Bool
    public let uses: [SkillUse]
}

