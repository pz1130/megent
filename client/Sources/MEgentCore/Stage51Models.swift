import Foundation

public struct StagedImport: Sendable, Equatable {
    public let id: String
    public let kind: String
}

public struct PluginListItem: Stage5Record, Identifiable {
    public let id: String
    public let name: String
    public let version: String
    public let source: String
    public let drawer: String
    public let enabled: Bool
    public let skills: Int
    public let connectors: Int
    public let pending: Int
}

public struct PluginLink: Stage5Record, Identifiable {
    public let id: String
    public let name: String
}

public struct PluginSkip: Stage5Record {
    public let part: String
    public let why: String
}

public struct PluginFailure: Stage5Record {
    public let name: String
    public let why: String
}

public struct PluginDeleted: Stage5Record {
    public let kind: String
    public let name: String
}

public struct PluginSlot: Stage5Record {
    public let name: String
    public let `where`: String
    public let header: String?
    public let `default`: String?
    public let requiredNow: Bool
}

public struct PluginShared: Stage5Record {
    public let id: String
    public let title: String
}

public struct PluginReportSkill: Stage5Record {
    public let key: String
    public let name: String
    public let description: String
    public let from: String
    public let hasScripts: Bool
    public let scriptLangs: [String]
    public let dropped: [String]
    public let clash: Bool
    public let deletedBefore: Bool
    public let offBefore: Bool
}

public struct PluginReportConnector: Stage5Record {
    public let key: String
    public let origName: String
    public let name: String
    public let title: String
    public let description: String
    public let kind: String?
    public let remoteAuth: String?
    public let remoteWhy: String?
    public let slots: [PluginSlot]
    public let sharedWith: PluginShared?
    public let pluginProgram: Bool
    public let replace: String?
    public let deletedBefore: Bool
    public let refused: String?
}

public struct PluginRemoved: Stage5Record {
    public let kind: String
    public let name: String
    public let action: String
}

public struct PluginMention: Stage5Record {
    public let file: String
    public let kind: String
    public let text: String
    public let note: String?
}

public struct PluginReportInfo: Stage5Record {
    public let name: String
    public let version: String
    public let author: String
    public let description: String
    public let intro: String
    public let readme: String?
    public let source: String
    public let url: String?
}

public struct PluginClash: Stage5Record {
    public let id: String
    public let name: String
}

public struct PluginReport: Stage5Record, Identifiable {
    public let id: String
    public let status: String
    public let kind: String
    public let plugin: PluginReportInfo
    public let skills: [PluginReportSkill]
    public let connectors: [PluginReportConnector]
    public let removedOnReplace: [PluginRemoved]
    public let skipped: [PluginSkip]
    public let suspicious: [ImportWarning]
    public let mentions: [PluginMention]
    public let scriptsNote: String?
    public let clash: PluginClash?
}

public struct PluginRecord: Stage5Record, Identifiable {
    public let id: String
    public let name: String
    public let version: String
    public let description: String
    public let author: String
    public let source: String
    public let url: String?
    public let drawer: String
    public let enabled: Bool
    public let skipped: [PluginSkip]
    public let failed: [PluginFailure]
    public let deletedParts: [PluginDeleted]
    public let importedAt: String
    public let updatedAt: String
    public let treeSha256: String
}

public struct PluginDetailSkill: Stage5Record, Identifiable {
    public let id: String
    public let name: String
    public let enabled: Bool
    public let ownEnabled: Bool
}

public struct PluginDetailConnector: Stage5Record, Identifiable {
    public let id: String
    public let title: String
    public let state: String
    public let ownEnabled: Bool
    public let sharedWith: [String]
    public let yours: Bool
}

public struct PluginNextStep: Stage5Record {
    public let connectorId: String?
    public let title: String?
    public let state: String
    public let why: String?
}

public struct PluginDetail: Stage5Record {
    public let plugin: PluginRecord
    public let skills: [PluginDetailSkill]
    public let connectors: [PluginDetailConnector]
    public let nextSteps: [PluginNextStep]
}

public struct MarketPlugin: Stage5Record {
    public let name: String
    public let description: String
    public let sourceKind: String
    public let why: String?
}

public struct PluginDeleteItem: Stage5Record, Identifiable {
    public let id: String
    public let title: String
}

public struct PluginDeleteKeep: Stage5Record, Identifiable {
    public let id: String
    public let title: String
    public let why: String
}

public struct PluginDeletePreview: Stage5Record {
    public let skills: [String]
    public let remove: [PluginDeleteItem]
    public let keep: [PluginDeleteKeep]
}
