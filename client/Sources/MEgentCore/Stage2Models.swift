import Foundation

public struct NeedsYouItem: Identifiable, Sendable, Equatable {
    public let id: String
    public let kind: String
    public let taskId: String?
    public let waiting: String
    public let card: CardModel?

    public init?(_ json: JSONValue) {
        guard let kind = json["kind"]?.stringValue, let waiting = json["waiting"]?.stringValue else { return nil }
        if kind == "task" {
            guard let taskId = json["task_id"]?.stringValue else { return nil }
            id = "task:\(taskId)"
            self.taskId = taskId
            card = nil
        } else {
            guard let card = CardModel(json) else { return nil }
            id = card.id
            taskId = card.taskId
            self.card = card
        }
        self.kind = kind
        self.waiting = waiting
    }
}

public struct TaskRow: Identifiable, Sendable, Equatable {
    public var id: String { taskId }
    public let taskId: String
    public let title: String
    public let stateText: String
    public let waiting: String?
    public let drawer: String
    public let origin: String

    public init?(_ json: JSONValue) {
        guard let taskId = json["task_id"]?.stringValue, let title = json["title"]?.stringValue,
              let stateText = json["state_text"]?.stringValue, let drawer = json["drawer"]?.stringValue,
              let origin = json["origin"]?.stringValue else { return nil }
        self.taskId = taskId
        self.title = title
        self.stateText = stateText
        self.drawer = drawer
        self.origin = origin
        waiting = json["waiting"]?.stringValue
    }
}

public struct BudgetLine: Sendable, Equatable {
    public let spent: String
    public let limit: String?
    public let estimated: Bool

    public init?(_ json: JSONValue) {
        guard let spent = json["spent"]?.stringValue, let estimated = json["estimated"]?.boolValue else { return nil }
        self.spent = spent
        self.estimated = estimated
        limit = json["limit"]?.stringValue
    }
}

public struct HomeV3: Sendable, Equatable {
    public let apiVersion: Int
    public let needsYou: [NeedsYouItem]
    public let needsYouCount: Int
    public let tasks: [TaskRow]
    public let budget: BudgetLine?
    public let recent: [RecentTask]
    public let health: Health
    public let copyMe: CopyMeStatus
    public let importStatus: ImportStatus?

    public init?(_ json: JSONValue) {
        guard let apiVersion = json["api_version"]?.intValue, apiVersion == clientAPIVersion,
              let needsYou = json["needs_you"].decodedArray(NeedsYouItem.init),
              let count = json["needs_you_count"]?.intValue, count == needsYou.count,
              let tasks = json["tasks"].decodedArray(TaskRow.init),
              let recent = json["recent"].decodedArray(RecentTask.init),
              let health = json["health"].flatMap(Health.init),
              let copyMe = json["copyme"].flatMap(CopyMeStatus.init) else { return nil }
        if let raw = json["budget"], raw != .null {
            guard let budget = BudgetLine(raw) else { return nil }
            self.budget = budget
        } else {
            budget = nil
        }
        if let raw = json["import"], raw != .null {
            guard let status = ImportStatus(raw) else { return nil }
            importStatus = status
        } else {
            importStatus = nil
        }
        self.apiVersion = apiVersion
        self.needsYou = needsYou
        needsYouCount = count
        self.tasks = tasks
        self.recent = recent
        self.health = health
        self.copyMe = copyMe
    }
}

public struct ConvRow: Identifiable, Sendable, Equatable {
    public let id: String
    public let kind: String
    public let title: String?
    public let stateText: String?
    public let waiting: String?
    public let drawer: String?
    public let lastAt: String?
    public let ended: Bool
    public let taskIds: [String]
    public let latestTask: String?
    public let latestRun: String?
    public let personaId: String?

    public init?(_ json: JSONValue) {
        guard let id = json["id"]?.stringValue, let kind = json["kind"]?.stringValue,
              let ended = json["ended"]?.boolValue, let taskIds = json["task_ids"].decodedArray(\.stringValue)
        else { return nil }
        self.id = id
        self.kind = kind
        self.ended = ended
        self.taskIds = taskIds
        title = json["title"]?.stringValue
        stateText = json["state_text"]?.stringValue
        waiting = json["waiting"]?.stringValue
        drawer = json["drawer"]?.stringValue
        lastAt = json["last_at"]?.stringValue
        latestTask = json["latest_task"]?.stringValue
        latestRun = json["latest_run"]?.stringValue
        personaId = json["persona_id"]?.stringValue
    }
}

public enum SidebarSection: Hashable, Sendable, CaseIterable {
    case needsYou, active, ended, general
}

public func sidebarSections(_ rows: [ConvRow]) -> [(SidebarSection, [ConvRow])] {
    let groups = Dictionary(grouping: rows) { row -> SidebarSection in
        if row.kind == "general" { return .general }
        if row.waiting != nil { return .needsYou }
        return row.ended ? .ended : .active
    }
    return SidebarSection.allCases.compactMap { section in groups[section].map { (section, $0) } }
}

public struct TaskDetail: Sendable, Equatable {
    public struct Plan: Sendable, Equatable {
        public struct Step: Sendable, Equatable {
            public let text: String
            public let done: Bool

            public init?(_ json: JSONValue) {
                guard let text = json["text"]?.stringValue, let done = json["done"]?.boolValue else { return nil }
                self.text = text
                self.done = done
            }
        }

        public let version: Int
        public let steps: [Step]

        public init?(_ json: JSONValue) {
            guard let version = json["version"]?.intValue, let steps = json["steps"].decodedArray(Step.init)
            else { return nil }
            self.version = version
            self.steps = steps
        }
    }

    public struct ToolStep: Identifiable, Sendable, Equatable {
        public let id: Int
        public let tool: String
        public let outcome: String
        public let at: String

        public init?(_ json: JSONValue) {
            guard let id = json["id"]?.intValue, let tool = json["tool"]?.stringValue,
                  let outcome = json["outcome"]?.stringValue, let at = json["at"]?.stringValue else { return nil }
            self.id = id
            self.tool = tool
            self.outcome = outcome
            self.at = at
        }
    }

    public struct Delivery: Sendable, Equatable {
        public struct Verified: Sendable, Equatable {
            public let text: String
            public let records: [Int]

            public init?(_ json: JSONValue) {
                guard let text = json["text"]?.stringValue,
                      let records = json["records"].decodedArray(\.intValue) else { return nil }
                self.text = text
                self.records = records
            }
        }

        public struct Unverified: Sendable, Equatable {
            public let text: String
            public let why: String?

            public init?(_ json: JSONValue) {
                guard let text = json["text"]?.stringValue else { return nil }
                self.text = text
                why = json["why"]?.stringValue
            }
        }

        public struct NotDone: Sendable, Equatable {
            public let text: String
            public let reason: String

            public init?(_ json: JSONValue) {
                guard let text = json["text"]?.stringValue, let reason = json["reason"]?.stringValue else { return nil }
                self.text = text
                self.reason = reason
            }
        }

        public let verified: [Verified]
        public let unverified: [Unverified]
        public let notDone: [NotDone]
        public let files: [String]
        public let nothingToDo: String?

        public init?(_ json: JSONValue) {
            guard let verified = json["verified"].decodedArray(Verified.init),
                  let unverified = json["unverified"].decodedArray(Unverified.init),
                  let notDone = json["not_done"].decodedArray(NotDone.init),
                  let files = json["files"].decodedArray(\.stringValue) else { return nil }
            self.verified = verified
            self.unverified = unverified
            self.notDone = notDone
            self.files = files
            nothingToDo = json["nothing_to_do"]?.stringValue
        }
    }

    public struct Install: Sendable, Equatable {
        public let source: String
        public let spec: String
        public let reason: String

        public init?(_ json: JSONValue) {
            guard let source = json["source"]?.stringValue, let spec = json["spec"]?.stringValue,
                  let reason = json["reason"]?.stringValue else { return nil }
            self.source = source
            self.spec = spec
            self.reason = reason
        }
    }

    public let taskId: String
    public let title: String
    public let state: String
    public let stateText: String
    public let drawer: String
    public let origin: String
    public let words: [String]
    public let plan: Plan?
    public let steps: [ToolStep]
    public let messages: [ChatItem]
    public let delivery: Delivery?
    public let installs: [Install]
    public let canUndo: Bool
    public let runSeconds: Double?
    /// "normal" 或 "fast"（极速模式）；旧控制服务不给这个字段时当 normal
    public let mode: String
    /// "on" | "off"；旧控制服务不给这个字段时当 on
    public let thinking: String
    /// "low" | "medium" | "high"；旧控制服务不给这个字段时当 medium
    public let effort: String
    /// "auto" | "on" | "off"；旧控制服务不给这个字段时当 auto
    public let memorySearch: String
    /// 发送框给这个任务选的模型（"服务商/模型"）；nil = 跟随干活模型
    public let chosenModel: String?

    public init?(_ json: JSONValue) {
        guard let taskId = json["task_id"]?.stringValue, let title = json["title"]?.stringValue,
              let state = json["state"]?.stringValue, let stateText = json["state_text"]?.stringValue,
              let drawer = json["drawer"]?.stringValue, let origin = json["origin"]?.stringValue,
              let words = json["words"].decodedArray(\.stringValue), let steps = json["steps"].decodedArray(ToolStep.init),
              let messages = json["messages"].decodedArray(ChatItem.init), let installs = json["installs"].decodedArray(Install.init),
              let canUndo = json["can_undo"]?.boolValue else { return nil }
        if let raw = json["plan"], raw != .null {
            guard let plan = Plan(raw) else { return nil }
            self.plan = plan
        } else {
            plan = nil
        }
        if let raw = json["delivery"], raw != .null {
            guard let delivery = Delivery(raw) else { return nil }
            self.delivery = delivery
        } else {
            delivery = nil
        }
        self.taskId = taskId
        self.title = title
        self.state = state
        self.stateText = stateText
        self.drawer = drawer
        self.origin = origin
        self.words = words
        self.steps = steps
        self.messages = messages
        self.installs = installs
        self.canUndo = canUndo
        runSeconds = json["run_seconds"]?.doubleValue
        mode = json["mode"]?.stringValue ?? "normal"
        thinking = json["thinking"]?.stringValue ?? "on"
        effort = json["effort"]?.stringValue ?? "medium"
        memorySearch = json["memory_search"]?.stringValue ?? "auto"
        chosenModel = json["chosen_model"]?.stringValue
    }
}

/// 当前干活模型的思考/强度能力快照（来自 settings["models.work_thinking_caps"]）。
public struct WorkThinkingCaps: Sendable, Equatable {
    public let checking: Bool
    public let canDisable: Bool
    public let canSetEffort: Bool

    public init(settings: JSONValue) {
        guard let raw = settings["models.work_thinking_caps"], raw != .null else {
            checking = false
            canDisable = true
            canSetEffort = true
            return
        }
        if raw["checking"]?.boolValue == true {
            checking = true
            canDisable = true
            canSetEffort = true
        } else {
            checking = false
            canDisable = raw["off"]?.boolValue ?? true
            canSetEffort = raw["effort"]?.boolValue ?? true
        }
    }
}

/// 发送框面板里的选择（模型、思考档、记忆档），都从设置快照算出来。
public struct ComposerChoices: Sendable, Equatable {
    public struct ModelOption: Sendable, Equatable, Identifiable, Hashable {
        public let provider: String
        public let model: String
        public var id: String { provider + "/" + model }
        public init(provider: String, model: String) { self.provider = provider; self.model = model }
    }
    public struct ProviderModels: Sendable, Equatable, Identifiable {
        public let provider: String
        public let models: [ModelOption]
        public var id: String { provider }
    }

    public let caps: WorkThinkingCaps
    /// 设置里的"干活用"模型（"默认"那一项）
    public let workModel: ModelOption?
    /// 发送框选的模型；没选、或者它的服务商已经不在了，就是 nil（= 跟随干活模型）
    public let picked: ModelOption?
    /// 各服务商的常用模型（按设置里的顺序）
    public let providers: [ProviderModels]
    /// 思考的当前档："off" | "low" | "medium" | "high"；模型不能调强度时开着就是 "on"
    public let thinkingLevel: String
    /// 设置里存的是"关"，但当前模型关不掉
    public let forcedOn: Bool
    public let memory: String

    public var nextModel: ModelOption? { picked ?? workModel }
    /// 思考分段按钮的档位
    public var levels: [String] { caps.canSetEffort ? ["off", "low", "medium", "high"] : ["off", "on"] }

    public init(settings: JSONValue) {
        caps = WorkThinkingCaps(settings: settings)
        let providerList = settings["models.providers"]?.arrayValue ?? []
        let ids = providerList.compactMap { $0["id"]?.stringValue }
        if let w = settings["models.slots"]?["work"], let p = w["provider"]?.stringValue, let m = w["model"]?.stringValue {
            workModel = ModelOption(provider: p, model: m)
        } else {
            workModel = nil
        }
        if let pick = settings["tasks.model"], let p = pick["provider"]?.stringValue,
           let m = pick["model"]?.stringValue, ids.contains(p) {
            picked = ModelOption(provider: p, model: m)
        } else {
            picked = nil
        }
        providers = providerList.compactMap { row in
            guard let id = row["id"]?.stringValue else { return nil }
            let names = (row["models"]?.arrayValue ?? []).compactMap(\.stringValue)
            var seen = Set<String>()
            let models = names.filter { seen.insert($0).inserted }.map { ModelOption(provider: id, model: $0) }
            return models.isEmpty ? nil : ProviderModels(provider: id, models: models)
        }
        let storedOff = settings["tasks.thinking"]?.stringValue == "off"
        let effort = settings["tasks.effort"]?.stringValue ?? "medium"
        forcedOn = storedOff && !caps.canDisable
        if storedOff && caps.canDisable {
            thinkingLevel = "off"
        } else {
            thinkingLevel = caps.canSetEffort ? effort : "on"
        }
        memory = settings["tasks.memory_search"]?.stringValue ?? "auto"
    }
}

public struct NoteRow: Identifiable, Sendable, Equatable {
    public let id: String
    public let drawer: String
    public let topic: String
    public let content: String
    public let status: String
    public let basis: [Int]
    public let lastUsedAt: String?
    /// "agent"：它干活时记的；"user"：你新建或改过的（它不能再改）。
    public let author: String
    public let version: Int

    public var byUser: Bool { author == "user" }

    public init?(_ json: JSONValue) {
        guard let id = json["id"]?.stringValue, let drawer = json["drawer"]?.stringValue,
              let topic = json["topic"]?.stringValue, let content = json["content"]?.stringValue,
              let status = json["status"]?.stringValue, let basis = json["basis"].decodedArray(\.intValue)
        else { return nil }
        self.id = id
        self.drawer = drawer
        self.topic = topic
        self.content = content
        self.status = status
        self.basis = basis
        lastUsedAt = json["last_used_at"]?.stringValue
        author = json["author"]?.stringValue ?? "agent"
        version = json["version"]?.intValue ?? 0
    }
}

public struct ScheduleRow: Identifiable, Sendable, Equatable {
    public let id: String
    public let text: String
    public let when: String
    public let drawer: String
    public let kind: String
    public let status: String
    public let nextDueAt: Date?
    public let est: String

    public init?(_ json: JSONValue) {
        guard let id = json["id"]?.stringValue, let text = json["text"]?.stringValue,
              let when = json["when"]?.stringValue, let drawer = json["drawer"]?.stringValue,
              let kind = json["kind"]?.stringValue, let status = json["status"]?.stringValue,
              let est = json["est"]?.stringValue else { return nil }
        self.id = id
        self.text = text
        self.when = when
        self.drawer = drawer
        self.kind = kind
        self.status = status
        nextDueAt = json["next_due_at"]?.doubleValue.map(Date.init(timeIntervalSince1970:))
        self.est = est
    }
}

public struct FolderItem: Codable, Equatable, Identifiable, Sendable {
    public var path: String
    public var drawer: String        // "work" | "personal"
    public var access: String        // "read" | "write"
    public var problem: String?      // nil | "denied" | "missing" | "not_dir"
    public var python: String?
    public var id: String { path }

    public init(path: String, drawer: String = "work", access: String = "read",
                problem: String? = nil, python: String? = nil) {
        self.path = path
        self.drawer = drawer
        self.access = access
        self.problem = problem
        self.python = python
    }

    public init?(_ json: JSONValue) {
        guard let path = json["path"]?.stringValue,
              let drawer = json["drawer"]?.stringValue,
              let access = json["access"]?.stringValue else { return nil }
        self.path = path
        self.drawer = drawer
        self.access = access
        self.problem = json["problem"]?.stringValue
        self.python = json["python"]?.stringValue
    }

    public var jsonObject: JSONValue {
        .object([
            "path": .string(path),
            "drawer": .string(drawer),
            "access": .string(access),
        ])
    }
}

public struct FolderProblem: Codable, Equatable, Sendable {
    public var key: String
    public var text: String

    public init(key: String, text: String) {
        self.key = key
        self.text = text
    }

    public init?(_ json: JSONValue) {
        guard let key = json["key"]?.stringValue, let text = json["text"]?.stringValue else { return nil }
        self.key = key
        self.text = text
    }
}

private extension Optional where Wrapped == JSONValue {
    func decodedArray<Element>(_ decode: (JSONValue) -> Element?) -> [Element]? {
        guard let raw = self?.arrayValue else { return nil }
        let decoded = raw.compactMap(decode)
        return decoded.count == raw.count ? decoded : nil
    }
}
