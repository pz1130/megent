import Foundation

/// 探测到的单个模型支持的能力类型，与后端 `megent/models/discover.py` 的 CAPABILITY_ORDER 对齐。
public enum ModelCapability: String, CaseIterable, Codable, Hashable, Sendable, Identifiable {
    case thinking
    case tools
    case vision
    case pdf
    case audio
    case webSearch = "web_search"

    public var id: String { rawValue }

    /// 本地化名称键（在 Localizable.strings 里定义）。
    public var titleKey: String {
        switch self {
        case .thinking: "settings.model_cap.thinking"
        case .tools: "settings.model_cap.tools"
        case .vision: "settings.model_cap.vision"
        case .pdf: "settings.model_cap.pdf"
        case .audio: "settings.model_cap.audio"
        case .webSearch: "settings.model_cap.web_search"
        }
    }

    public var sfSymbol: String {
        switch self {
        case .thinking: "brain"
        case .tools: "wrench.and.screwdriver"
        case .vision: "eye"
        case .pdf: "doc.text"
        case .audio: "waveform"
        case .webSearch: "globe"
        }
    }
}

/// 供应商模型探测返回的一条可用模型。
public struct DiscoveredModel: Identifiable, Equatable, Hashable, Sendable {
    public let id: String
    public let displayName: String?
    public let contextLength: Int?
    public let capabilities: [ModelCapability]

    public init(id: String, displayName: String? = nil, contextLength: Int? = nil,
                capabilities: [ModelCapability] = []) {
        self.id = id
        self.displayName = displayName
        self.contextLength = contextLength
        self.capabilities = capabilities
    }

    public var contextBadge: String? {
        guard let n = contextLength, n >= 1000 else { return nil }
        if n >= 1_000_000 {
            return n % 1_000_000 == 0 ? "\(n / 1_000_000)M" : String(format: "%.1fM", Double(n) / 1_000_000)
        }
        return n % 1_000 == 0 ? "\(n / 1_000)K" : String(format: "%.0fK", Double(n) / 1_000)
    }
}

/// `models.discover` RPC 的解析结果。
public struct ModelDiscoveryResult: Equatable, Sendable {
    public let models: [DiscoveredModel]
    public let error: String?

    public init(models: [DiscoveredModel], error: String? = nil) {
        self.models = models
        self.error = error
    }

    public static func parse(_ json: JSONValue) -> ModelDiscoveryResult {
        let error = json["error"]?.stringValue.flatMap { $0.isEmpty ? nil : $0 }
        let items = json["models"]?.arrayValue ?? []
        let models: [DiscoveredModel] = items.compactMap { item in
            guard let id = item["id"]?.stringValue, !id.isEmpty else { return nil }
            let display = item["display_name"]?.stringValue.flatMap { $0.isEmpty || $0 == id ? nil : $0 }
            let ctx = item["context_length"]?.intValue.map { Int($0) }
            let caps = (item["capabilities"]?.arrayValue ?? [])
                .compactMap(\.stringValue)
                .compactMap(ModelCapability.init(rawValue:))
            return DiscoveredModel(id: id, displayName: display, contextLength: ctx, capabilities: caps)
        }
        return ModelDiscoveryResult(models: models, error: error)
    }

    /// 在逗号分隔的模型字符串中切换某个模型（增删同步，最多保留 maxCount 个）。
    public static func toggling(_ modelId: String, in text: String, maxCount: Int = 20) -> String {
        var seen = Set<String>()
        var list = text.split(whereSeparator: { $0 == "," || $0 == "，" || $0 == "\n" })
            .map { $0.trimmingCharacters(in: .whitespaces) }
            .filter { !$0.isEmpty && seen.insert($0).inserted }
        if let idx = list.firstIndex(of: modelId) {
            list.remove(at: idx)
        } else if list.count < maxCount {
            list.append(modelId)
        }
        return list.joined(separator: ", ")
    }
}
