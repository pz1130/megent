import AppKit
import Foundation
import MEgentCore
import SwiftUI

private let providerKinds = ["anthropic", "openai", "gemini", "deepseek", "dashscope", "moonshot",
                             "zhipu", "openai_compat", "anthropic_compat"]
private let slotNames = ["work", "background"]
private let habitTypes = ["email", "message", "document", "other"]

/// 一行供应商。比较时不看 rowId：重读回来的行是新造的，内容一样就算没改过（见 Draft）
struct ProviderRow: Equatable, Sendable {
    var rowId = UUID()
    var id = ""
    var kind = "anthropic"
    var baseURL = ""
    var contextSize = "200000"
    var maxOutputTokens: Int?
    /// 常用模型（逗号分隔），发送框的模型下拉从这里列
    var models = ""
    var inputPrice = ""
    var outputPrice = ""
    var currency = ""
    var key = ""
    var keyError: String?
    static func == (a: Self, b: Self) -> Bool {
        (a.id, a.kind, a.baseURL, a.contextSize, a.key, a.keyError) == (b.id, b.kind, b.baseURL, b.contextSize, b.key, b.keyError)
            && (a.inputPrice, a.outputPrice, a.currency) == (b.inputPrice, b.outputPrice, b.currency)
            && a.maxOutputTokens == b.maxOutputTokens && a.models == b.models
    }
}

struct MailRow: Equatable, Sendable {
    var rowId = UUID()
    var name = "", imapHost = "", imapPort = "993", smtpHost = "", smtpPort = "465", username = ""
    var drawer = "personal"
    var code = ""
    var codeError: String?
    static func == (a: Self, b: Self) -> Bool {
        (a.name, a.imapHost, a.imapPort, a.smtpHost) == (b.name, b.imapHost, b.imapPort, b.smtpHost)
            && (a.smtpPort, a.username, a.drawer, a.code, a.codeError)
                == (b.smtpPort, b.username, b.drawer, b.code, b.codeError)
    }
}

struct SlotValue: Equatable, Sendable {
    var provider = ""
    var model = ""
}

private struct FallbackPriceDraft: Equatable, Sendable {
    var input = ""
    var output = ""
}

private struct TaskLimitDraft: Equatable, Sendable {
    var cost = ""
    var minutes = ""
    var calls = ""
}

private struct QuietHoursDraft: Equatable, Sendable {
    var start = ""
    var end = ""
}

private struct HabitLearningDraft: Equatable, Sendable {
    var paused = false
    var excluded: Set<String> = []
}

private struct WeeklyScheduleDraft: Equatable, Sendable {
    var weekday = "6"
    var time = "20:00"
}

/// 设置页（第 3.1、3.2 节）：模型、飞书、邮箱、任务与习惯、界面语言和诊断。
/// 显示的值只从 ClientStore.settings 来；保存成功后整份重读（控制服务按新设置翻译好的文字也跟着换）。
/// 每一块输入用 Draft 包着：改过、还没存好的不被重读盖掉（包括存 key 时出错的那一行和它的提示）。
struct SettingsView: View {
    @Environment(AppModel.self) private var model
    @Environment(\.accessibilityReduceMotion) private var reduceMotion
    @UIState private var providers = Draft<[ProviderRow]>([])
    @UIState private var slots: [String: Draft<SlotValue>] = [:]
    @UIState private var feishuAppId = Draft("")
    @UIState private var feishuSecret = ""
    @UIState private var feishuMessage: String?
    @UIState private var mails = Draft<[MailRow]>([])
    @UIState private var fallbackPrice = Draft(FallbackPriceDraft())
    @UIState private var taskLimits = Draft(TaskLimitDraft())
    @UIState private var quietHours = Draft(QuietHoursDraft())
    @UIState private var habitLearning = Draft(HabitLearningDraft())
    @UIState private var weeklyAt = Draft(WeeklyScheduleDraft())
    @UIState private var weeklyLast: WeeklyLast?
    @UIState private var weeklyUndoMessages: [Int: String] = [:]
    @UIState private var weeklyBusyIds: Set<Int> = []
    @UIState private var message: String?
    @UIState private var loadedVersion: JSONValue = .null
    @UIState private var busy = false
    @UIState private var saveStates: [String: SettingsSaveState] = [:]
    @UIState private var providerSheetOpen = false
    @UIState private var providerDraft = ProviderRow()
    @UIState private var providerIsNew = false
    @UIState private var discoveredModels: [DiscoveredModel] = []
    @UIState private var discoveringModels = false
    @UIState private var discoverError: String?
    @UIState private var discoverGeneration = 0
    @UIState private var discoveredByProvider: [String: [DiscoveredModel]] = [:]
    @UIState private var discoveringProviderIds: Set<String> = []
    @UIState private var discoverErrorByProvider: [String: String] = [:]
    @UIState private var mailSheetOpen = false
    @UIState private var mailDraft = MailRow()
    @UIState private var mailIsNew = false
    @UIState private var feishuSheetOpen = false
    @UIState private var sheetError: String?
    @UIState private var sheetSaving = false
    @UIState private var confirmDeleteAccount = false
    @AppStorage(FeatureHints.key) private var showFeatureHints = true

    @UIState private var category: Category
    private let importPersona: String?

    init(initialCategory: Category = .models, importPersona: String? = nil) {
        _category = UIState(initialValue: initialCategory)
        self.importPersona = importPersona
    }
    @UIState private var categoryBarCollapsed = false
    @UIState private var folders: [FolderItem] = []
    @UIState private var folderProblems: [FolderProblem] = []
    @UIState private var promptsDirty = false
    @UIState private var pendingCategory: Category?
    @UIState private var confirmPromptLeave = false

    enum Category: Int, CaseIterable {
        case models, communications, folders, imports, computer, connectors, letgo, weekly, automation, management, prompts, storage

        var key: String {
            switch self {
            case .models: "settings.models"
            case .communications: "settings.communications"
            case .folders: "settings.category.folders"
            case .imports: "settings.imports"
            case .computer: "settings.computer.title"
            case .connectors: "settings.connectors.title"
            case .letgo: "letgo.page.title"
            case .weekly: "settings.weekly.title"
            case .automation: "settings.automation"
            case .management: "settings.management"
            case .prompts: "settings.prompts"
            case .storage: "storage.title"
            }
        }

        var descKey: String {
            switch self {
            case .models: "settings.models_desc"
            case .communications: "settings.communications_desc"
            case .folders: "settings.folders.desc"
            case .imports: "settings.imports_desc"
            case .computer: "settings.computer.desc"
            case .connectors: "settings.connectors.desc"
            case .letgo: "settings.letgo.desc"
            case .weekly: "settings.weekly.desc"
            case .automation: "settings.automation_desc"
            case .management: "settings.management_desc"
            case .prompts: "settings.prompts_desc"
            case .storage: "storage.desc"
            }
        }

        var icon: String {
            switch self {
            case .models: "cpu"
            case .communications: "bubble.left.and.bubble.right"
            case .folders: "folder"
            case .imports: "tray.and.arrow.down"
            case .computer: "desktopcomputer"
            case .connectors: "puzzlepiece.extension"
            case .letgo: "hand.raised"
            case .weekly: "calendar"
            case .automation: "slider.horizontal.3"
            case .management: "gearshape.2"
            case .prompts: "text.quote"
            case .storage: "internaldrive"
            }
        }
    }

    var body: some View {
        VStack(spacing: 0) {
            categoryBar
            Rectangle()
                .fill(WorkspaceStyle.line)
                .frame(height: 0.75)

            if category == .prompts {
                PromptsPane(dirty: $promptsDirty)
            } else if category == .imports {
                ImportView(initialPersona: importPersona)
                    .disabled(!model.connected || model.versionMismatch)
            } else {
            ScrollView {
                VStack(alignment: .leading, spacing: 18) {
                    sectionHeader

                    if let message {
                        WorkspaceNotice(text: message)
                    }

                    switch category {
                    case .models: modelsSection
                    case .communications: communicationsSection
                    case .folders: foldersSection
                    case .computer: ComputerSettingsView()
                    case .connectors: SkillsConnectorsView()
                    case .letgo: LetGoView()
                    case .weekly: weeklySection
                    case .automation: automationSection
                    case .management: managementSection
                    case .storage: StorageView()
                    case .prompts, .imports: EmptyView()
                    }
                }
                .frame(maxWidth: 720)
                .padding(.horizontal, 28)
                .padding(.vertical, 24)
                .frame(maxWidth: .infinity)
            }
            .id(category)
            .disabled(busy || !model.connected || model.versionMismatch)
            }
        }
        .confirmationDialog(t("prompts.discard_edits"), isPresented: $confirmPromptLeave) {
            Button(t("prompts.discard_pending"), role: .destructive) {
                if let pendingCategory { category = pendingCategory; promptsDirty = false }
            }
            Button(t("common.cancel"), role: .cancel) { pendingCategory = nil }
        }
        .onAppear(perform: load)
        .onChange(of: model.settings) { load() }
        .task(id: category) {
            if category == .folders {
                await refreshFolders()
            } else if category == .weekly {
                await refreshWeeklyLast()
            }
        }
    }

    // MARK: - Category Bar & Header

    private var categoryBar: some View {
        HStack(spacing: 12) {
            if categoryBarCollapsed {
                HStack(spacing: 8) {
                    Image(systemName: category.icon)
                        .font(.system(size: 13, weight: .semibold))
                        .foregroundStyle(.secondary)
                    Text(t(category.key))
                        .font(.system(size: 13, weight: .semibold))
                        .lineLimit(1)
                }
            } else {
                SettingsCategoryBar(selection: Binding(get: { category }, set: { next in
                    guard next != category else { return }
                    if category == .prompts && promptsDirty { pendingCategory = next; confirmPromptLeave = true }
                    else { category = next }
                }))
            }

            Spacer(minLength: 8)

            if hasUnsavedChanges {
                StatusPill(
                    text: t("settings.unsaved"),
                    showDot: true,
                    inverted: true
                )
            }

            if busy {
                ProgressView().controlSize(.small)
            }

            Button {
                withAnimation(reduceMotion ? nil : .easeInOut(duration: 0.2)) {
                    categoryBarCollapsed.toggle()
                }
            } label: {
                HStack(spacing: 5) {
                    Image(systemName: categoryBarCollapsed ? "chevron.down" : "chevron.up")
                        .font(.system(size: 11, weight: .semibold))
                    if categoryBarCollapsed {
                        Text(t("settings.categories.expand"))
                            .font(.system(size: 12, weight: .medium))
                    }
                }
                .foregroundStyle(.secondary)
                .padding(.horizontal, categoryBarCollapsed ? 10 : 8)
                .frame(height: 28)
                .background(WorkspaceStyle.surfaceElevated, in: Capsule())
                .overlay(Capsule().strokeBorder(WorkspaceStyle.line, lineWidth: 0.75))
            }
            .buttonStyle(.plain)
            .help(t(categoryBarCollapsed ? "settings.categories.expand" : "settings.categories.collapse"))
            .accessibilityLabel(t(categoryBarCollapsed ? "settings.categories.expand" : "settings.categories.collapse"))
        }
        .padding(.horizontal, 20)
        .padding(.vertical, categoryBarCollapsed ? 7 : 2)
        .background(WorkspaceStyle.surface)
    }

    private var sectionHeader: some View {
        HStack(spacing: 12) {
            WorkspaceIcon(symbol: category.icon, size: 38)
            VStack(alignment: .leading, spacing: 2) {
                Text(t(category.key))
                    .font(.system(size: 18, weight: .semibold))
                    .accessibilityAddTraits(.isHeader)
                Text(t(category.descKey))
                    .font(.system(size: 12.5))
                    .foregroundStyle(.secondary)
                    .featureHint()
            }
            Spacer()
        }
        .padding(.bottom, 2)
    }

    /// 普通设置都自动保存了；只有提示词页还有"改了没存"。
    private var hasUnsavedChanges: Bool { category == .prompts && promptsDirty }

    private func t(_ key: String) -> String { model.t(key) }
    private func present(_ name: String) -> Bool { model.settings["secrets_present"]?[name]?.boolValue == true }

    // ---- 从设置装进输入框 ----

    private func load() {
        let s = model.settings
        guard s != .null, s != loadedVersion else { return }
        loadedVersion = s
        providers.refresh((s["models.providers"]?.arrayValue ?? []).map { p in
            var r = ProviderRow()
            r.id = p["id"]?.stringValue ?? ""
            r.kind = p["kind"]?.stringValue ?? "anthropic"
            r.baseURL = p["base_url"]?.stringValue ?? ""
            r.contextSize = p["context_size"]?.intValue.map(String.init) ?? ""
            r.maxOutputTokens = p["max_output_tokens"]?.intValue
            r.models = (p["models"]?.arrayValue ?? []).compactMap(\.stringValue).joined(separator: ", ")
            let price = s["models.prices"]?[r.id]
            r.inputPrice = priceText(price?["input_per_mtok"])
            r.outputPrice = priceText(price?["output_per_mtok"])
            r.currency = price?["currency"]?.stringValue ?? ""
            return r
        })
        for name in slotNames {
            slots[name, default: Draft(SlotValue())].refresh(configuredSlot(name, in: s))
        }
        feishuAppId.refresh(s["channels.feishu.app_id"]?.stringValue ?? "")
        mails.refresh((s["mail.accounts"]?.arrayValue ?? []).map { a in
            var m = MailRow()
            m.name = a["name"]?.stringValue ?? ""
            m.imapHost = a["imap_host"]?.stringValue ?? ""
            m.imapPort = a["imap_port"]?.intValue.map(String.init) ?? ""
            m.smtpHost = a["smtp_host"]?.stringValue ?? ""
            m.smtpPort = a["smtp_port"]?.intValue.map(String.init) ?? ""
            m.username = a["username"]?.stringValue ?? ""
            m.drawer = a["drawer"]?.stringValue ?? "personal"
            return m
        })
        let rates = s["budget.fallback_price"]
        fallbackPrice.refresh(FallbackPriceDraft(input: priceText(rates?["input_per_mtok"]),
                                                output: priceText(rates?["output_per_mtok"])))
        let limits = s["limits.task_default"]
        taskLimits.refresh(TaskLimitDraft(cost: priceText(limits?["cost"]), minutes: priceText(limits?["minutes"]),
                                         calls: priceText(limits?["tool_calls"])))
        let quiet = s["quiet.hours"]
        quietHours.refresh(QuietHoursDraft(start: quiet?["start"]?.stringValue ?? "", end: quiet?["end"]?.stringValue ?? ""))
        let learning = s["habits.learning"]
        habitLearning.refresh(HabitLearningDraft(paused: learning?["paused"]?.boolValue ?? false,
            excluded: Set(learning?["off_types"]?.arrayValue?.compactMap(\.stringValue) ?? [])))
        let weekly = s["weekly.at"]
        let weekdayVal = weekly?["weekday"]?.intValue ?? 6
        let timeVal = weekly?["time"]?.stringValue ?? "20:00"
        weeklyAt.refresh(WeeklyScheduleDraft(weekday: String(weekdayVal), time: timeVal))
        if category == .folders {
            Task { await refreshFolders() }
        } else if category == .weekly {
            Task { await refreshWeeklyLast() }
        }
    }

    // ---- 1. 模型 ----

    /// 每种供应商：给人看的名字、默认的上下文长度、要不要自己填接口地址
    private static let kindInfo: [String: (name: String, context: String, needsURL: Bool)] = [
        "anthropic": ("Anthropic (Claude)", "200000", false),
        "openai": ("OpenAI (GPT)", "128000", false),
        "gemini": ("Google Gemini", "1000000", false),
        "deepseek": ("DeepSeek", "128000", false),
        "dashscope": ("阿里云百炼 / 通义 (DashScope)", "128000", false),
        "moonshot": ("Moonshot (Kimi)", "128000", false),
        "zhipu": ("智谱 (GLM)", "128000", false),
        "openai_compat": ("OpenAI 兼容接口（自填地址）", "128000", true),
        "anthropic_compat": ("Anthropic 兼容接口（自填地址）", "200000", true),
    ]

    /// 换供应商时：名字和上下文长度还是上一种的默认值（没改过），就跟着换成新的默认值
    private func kindBinding(_ p: Binding<ProviderRow>) -> Binding<String> {
        Binding(get: { p.wrappedValue.kind }, set: { new in
            let old = p.wrappedValue.kind
            if p.wrappedValue.id.isEmpty || p.wrappedValue.id == old.replacingOccurrences(of: "_compat", with: "") {
                p.wrappedValue.id = new.replacingOccurrences(of: "_compat", with: "")
            }
            if p.wrappedValue.contextSize.isEmpty || p.wrappedValue.contextSize == Self.kindInfo[old]?.context {
                p.wrappedValue.contextSize = Self.kindInfo[new]?.context ?? "128000"
            }
            if old != new {
                discoveredModels = []
                discoverError = nil
            }
            p.wrappedValue.kind = new
        })
    }

    private var modelsSection: some View {
        VStack(alignment: .leading, spacing: 22) {
            VStack(alignment: .leading, spacing: 8) {
                HStack(spacing: 8) {
                    Text(t("settings.providers_title"))
                        .font(.system(size: 14, weight: .semibold))
                        .accessibilityAddTraits(.isHeader)
                    Spacer(minLength: 6)
                    Button { openProvider(nil) } label: {
                        Label(t("settings.add_provider"), systemImage: "plus")
                    }
                    .buttonStyle(ToolbarPillButtonStyle())
                }
                .padding(.horizontal, 4)
                if providers.value.isEmpty {
                    Text(t("settings.no_provider"))
                        .font(.system(size: 12))
                        .foregroundStyle(.secondary)
                        .padding(.horizontal, 4)
                }
                LazyVGrid(columns: [GridItem(.adaptive(minimum: 330), spacing: 14)], spacing: 14) {
                    ForEach(providers.value, id: \.id) { row in
                        ProviderTicket(data: ticketData(row), labels: ticketLabels) { openProvider(row) }
                    }
                }
            }
            modelRolesGroup
        }
        .sheet(isPresented: $providerSheetOpen) { providerSheet }
    }

    private var ticketLabels: ProviderTicket.Labels {
        .init(keySaved: t("settings.key_saved_short"), noKey: t("settings.key_missing"),
              switching: t("settings.ticket.switching"), context: t("settings.ticket.context"),
              input: t("settings.ticket.input"), output: t("settings.ticket.output"),
              currency: t("settings.ticket.currency"), idLabel: t("settings.ticket.id"))
    }

    /// 把一个服务商拼成"登机牌"要显示的内容：它被哪个用途用着、用的哪个模型、单价、密钥状态。
    private func ticketData(_ row: ProviderRow) -> ProviderTicketData {
        let needsURL = Self.kindInfo[row.kind]?.needsURL == true
        let roles = slotNames.filter { configuredSlot($0, in: model.settings).provider == row.id }
        let usage = roles.count >= 2 ? t("settings.ticket.both")
            : roles.first.map { t("settings.slot.\($0)") } ?? t("settings.ticket.unused")
        var seen = Set<String>()
        let models = roles.map { configuredSlot($0, in: model.settings).model }.filter { !$0.isEmpty && seen.insert($0).inserted }
        let switching = slotNames.contains { model.settings["models.pending_\($0)"]?["provider"]?.stringValue == row.id }
        let pending = roles.compactMap(pendingSlotText).first
        let host = URL(string: row.baseURL)?.host
        let note = pending ?? (needsURL ? (row.baseURL.isEmpty ? t("settings.ticket.no_url") : row.baseURL)
                                        : t("settings.ticket.note_default"))
        return ProviderTicketData(
            kindName: shortKindName(row.kind),
            providerId: row.id,
            code: String(row.id.uppercased().prefix(8)),
            fromLine: needsURL ? (host ?? t("settings.ticket.custom_url")) : t("settings.ticket.official"),
            usage: usage,
            model: models.joined(separator: " / "),
            context: contextText(row.contextSize),
            inputPrice: row.inputPrice,
            outputPrice: row.outputPrice,
            currency: row.currency,
            note: note,
            status: switching ? .switching : (present("model:\(row.id)") ? .keySaved : .noKey)
        )
    }

    /// 卡片上用的短名字：去掉括号里的说明（"Anthropic 兼容接口（自填地址）" → "Anthropic 兼容接口"）。
    private func shortKindName(_ kind: String) -> String {
        let full = Self.kindInfo[kind]?.name ?? kind
        let cut = full.firstIndex(where: { $0 == "（" || $0 == "(" }) ?? full.endIndex
        let short = full[..<cut].trimmingCharacters(in: .whitespaces)
        return short.isEmpty ? full : short
    }

    private func contextText(_ raw: String) -> String {
        guard let n = Int(raw), n > 0 else { return raw }
        if n >= 1_000_000, n % 1_000_000 == 0 { return "\(n / 1_000_000)M" }
        if n >= 1_000 { return n % 1_000 == 0 ? "\(n / 1_000)K" : String(format: "%.1fK", Double(n) / 1_000) }
        return String(n)
    }

    private func providerSummary(_ row: ProviderRow) -> String {
        let key = t(present("model:\(row.id)") ? "settings.key_saved_short" : "settings.key_missing")
        return row.id.isEmpty ? key : "\(row.id) · \(key)"
    }

    private func openProvider(_ row: ProviderRow?) {
        providerDraft = row ?? ProviderRow(id: "anthropic")
        providerIsNew = row == nil
        sheetError = nil
        discoveredModels = []
        discoveringModels = false
        discoverError = nil
        discoverGeneration += 1
        providerSheetOpen = true
    }

    private func canDiscoverProvider(_ row: ProviderRow, keySaved: Bool) -> Bool {
        guard !trimmed(row.key).isEmpty || keySaved else { return false }
        if Self.kindInfo[row.kind]?.needsURL == true {
            let url = trimmed(row.baseURL)
            guard url.hasPrefix("https://"), let host = URL(string: url)?.host, !host.isEmpty else { return false }
        }
        return true
    }

    private func autoDiscoverKey(row: ProviderRow, keySaved: Bool) -> String {
        guard providerSheetOpen, canDiscoverProvider(row, keySaved: keySaved) else { return "" }
        let typedKey = trimmed(row.key)
        guard keySaved || typedKey.count >= 12 else { return "" }
        let needsURL = Self.kindInfo[row.kind]?.needsURL == true
        let urlPart = needsURL ? trimmed(row.baseURL) : ""
        let keyPart = typedKey.isEmpty ? "saved:\(trimmed(row.id))" : "typed:\(typedKey)"
        return "\(row.rowId.uuidString)|\(row.kind)|\(urlPart)|\(keyPart)"
    }

    private func discoverModels(debounceMs: UInt64 = 0) async {
        let row = providerDraft
        let keySaved = !providerIsNew && present("model:\(row.id)")
        guard canDiscoverProvider(row, keySaved: keySaved) else { return }
        discoverGeneration += 1
        let gen = discoverGeneration
        if debounceMs > 0 {
            do { try await Task.sleep(for: .milliseconds(debounceMs)) } catch { return }
            guard !Task.isCancelled, gen == discoverGeneration, providerSheetOpen else { return }
        }
        discoveringModels = true
        discoverError = nil
        let needsURL = Self.kindInfo[row.kind]?.needsURL == true
        let baseURL = needsURL ? trimmed(row.baseURL) : ""
        let pid = trimmed(row.id)
        let typedKey = trimmed(row.key)
        let params: [String: JSONValue] = [
            "kind": .string(row.kind),
            "provider_id": pid.isEmpty ? .null : .string(pid),
            "base_url": baseURL.isEmpty ? .null : .string(baseURL),
            "api_key": typedKey.isEmpty ? .null : .string(typedKey),
        ]
        do {
            let raw = try await model.call("models.discover", params)
            guard !Task.isCancelled, gen == discoverGeneration, providerSheetOpen else { return }
            let result = ModelDiscoveryResult.parse(raw)
            discoveredModels = result.models
            if !pid.isEmpty && !result.models.isEmpty {
                discoveredByProvider[pid] = result.models
            }
            if let err = result.error {
                discoverError = err
            } else if result.models.isEmpty {
                discoverError = t("settings.models_discover_empty")
            } else {
                discoverError = nil
            }
        } catch {
            guard !Task.isCancelled, gen == discoverGeneration, providerSheetOpen else { return }
            discoverError = errorText(error)
        }
        if gen == discoverGeneration {
            discoveringModels = false
        }
    }

    private var providerSheet: some View {
        let row = providerDraft
        let keySaved = !providerIsNew && present("model:\(row.id)")
        let canDiscover = canDiscoverProvider(row, keySaved: keySaved)
        let autoKey = autoDiscoverKey(row: row, keySaved: keySaved)
        return SettingsSheet(
            title: providerIsNew ? t("settings.add_provider") : (Self.kindInfo[row.kind]?.name ?? row.kind),
            error: sheetError, saving: sheetSaving, canSave: !trimmed(row.id).isEmpty,
            width: 540, maxHeight: 740,
            onDelete: providerIsNew ? nil : { confirmDeleteAccount = true },
            onCancel: {
                discoverGeneration += 1
                providers.revert()
                providerSheetOpen = false
            },
            onSave: saveProviderSheet
        ) {
            SettingsDropdown(title: t("settings.provider_kind"), selection: kindBinding($providerDraft),
                             options: providerKinds.map { .init(id: $0, title: Self.kindInfo[$0]?.name ?? $0) })
            SettingsInput(title: t("settings.provider_id"), text: $providerDraft.id, prompt: t("settings.provider_id_hint"))
            if Self.kindInfo[row.kind]?.needsURL == true {
                SettingsInput(title: t("settings.base_url"), text: $providerDraft.baseURL, prompt: "https://…")
            }
            HStack(alignment: .top, spacing: 12) {
                SettingsInput(title: t("settings.context_size"), text: $providerDraft.contextSize)
                SettingsInput(title: "API key", text: $providerDraft.key,
                              prompt: t(keySaved ? "settings.key_saved" : "settings.key_hint"), secure: true)
            }
            ModelDiscoverySection(
                modelsText: $providerDraft.models,
                discovered: discoveredModels,
                discovering: discoveringModels,
                error: discoverError,
                canDiscover: canDiscover,
                onDiscover: { Task { await discoverModels(debounceMs: 0) } }
            )
            Text(t("settings.pricing"))
                .font(.system(size: 12.5, weight: .semibold))
            HStack(alignment: .top, spacing: 12) {
                SettingsInput(title: t("settings.price_in"), text: $providerDraft.inputPrice)
                SettingsInput(title: t("settings.price_out"), text: $providerDraft.outputPrice)
                SettingsInput(title: t("settings.currency"), text: $providerDraft.currency)
            }
        }
        .task(id: autoKey) {
            guard !autoKey.isEmpty else { return }
            let isSavedOpen = trimmed(providerDraft.key).isEmpty && keySaved && discoveredModels.isEmpty
            await discoverModels(debounceMs: isSavedOpen ? 0 : 650)
        }
        .confirmationDialog(t("settings.remove_confirm"), isPresented: $confirmDeleteAccount) {
            Button(t("settings.remove"), role: .destructive) { deleteProviderSheet() }
            Button(t("common.cancel"), role: .cancel) {}
        }
    }

    private func saveProviderSheet() {
        let draft = providerDraft
        if let i = providers.value.firstIndex(where: { $0.rowId == draft.rowId }) {
            providers.value[i] = draft
        } else {
            providers.value.append(draft)
        }
        sheetSaving = true
        sheetError = nil
        Task {
            defer { sheetSaving = false }
            do {
                try await saveProviders()
                providerSheetOpen = false
            } catch {
                if let saved = providers.value.first(where: { $0.rowId == draft.rowId }) { providerDraft = saved }
                sheetError = providerDraft.keyError ?? errorText(error)
            }
            try? await model.resyncNow()
        }
    }

    private func deleteProviderSheet() {
        let rowId = providerDraft.rowId
        providers.value.removeAll { $0.rowId == rowId }
        sheetSaving = true
        sheetError = nil
        Task {
            defer { sheetSaving = false }
            do {
                try await saveProviders()
                providerSheetOpen = false
            } catch {
                sheetError = errorText(error)
            }
            try? await model.resyncNow()
        }
    }

    private var modelRolesGroup: some View {
        var seen = Set<String>()
        let ids = providers.value.map(\.id).filter { !$0.isEmpty && seen.insert($0).inserted }
        let options = [SettingsDropdown.Option(id: "", title: t("settings.slot_none"))]
            + ids.map { .init(id: $0, title: $0) }

        return SettingsGroup(title: t("settings.model_assignment"), status: saveStates["slots"]) {
            ForEach(Array(slotNames.enumerated()), id: \.element) { index, name in
                if index > 0 { SettingsDivider() }
                let providerId = slots[name]?.value.provider ?? ""
                let providerRow = providers.value.first { $0.id == providerId }
                let common = providerRow.map { Self.modelNames($0.models) } ?? []
                SettingsRow(label: t("settings.slot.\(name)"), detail: pendingSlotText(name)) {
                    HStack(spacing: 8) {
                        PillDropdown(title: t("settings.provider_kind"), selection: slotProviderBinding(name),
                                     options: options, width: 140)
                        SlotModelPicker(
                            title: t("settings.model_name"),
                            text: slotBinding(name, \.model),
                            prompt: t("settings.model_hint"),
                            width: 240,
                            providerSelected: !providerId.isEmpty,
                            commonModels: common,
                            discovered: discoveredByProvider[providerId] ?? [],
                            discovering: discoveringProviderIds.contains(providerId),
                            error: discoverErrorByProvider[providerId],
                            onCommit: commitSlots,
                            onDiscover: {
                                guard let providerRow else { return }
                                Task { await discoverModelsForSlot(providerRow) }
                            }
                        )
                    }
                }
            }
        }
    }

    private func discoverModelsForSlot(_ row: ProviderRow) async {
        let pid = trimmed(row.id)
        guard !pid.isEmpty, !discoveringProviderIds.contains(pid) else { return }
        discoveringProviderIds.insert(pid)
        discoverErrorByProvider.removeValue(forKey: pid)
        defer { discoveringProviderIds.remove(pid) }
        let needsURL = Self.kindInfo[row.kind]?.needsURL == true
        let baseURL = needsURL ? trimmed(row.baseURL) : ""
        let params: [String: JSONValue] = [
            "kind": .string(row.kind),
            "provider_id": .string(pid),
            "base_url": baseURL.isEmpty ? .null : .string(baseURL),
            "api_key": .null,
        ]
        do {
            let raw = try await model.call("models.discover", params)
            let result = ModelDiscoveryResult.parse(raw)
            if !result.models.isEmpty {
                discoveredByProvider[pid] = result.models
            }
            if let err = result.error {
                discoverErrorByProvider[pid] = err
            }
        } catch {
            discoverErrorByProvider[pid] = errorText(error)
        }
    }

    private func pendingSlotText(_ name: String) -> String? {
        guard let candidate = model.settings["models.pending_\(name)"]?["model"]?.stringValue else { return nil }
        let current = model.settings["models.slots"]?[name]?["model"]?.stringValue
            ?? (name == "background" ? model.settings["models.slots"]?["work"]?["model"]?.stringValue : nil)
        let pending = String(format: t("settings.pending_model"), candidate)
        return current.map { pending + " · " + String(format: t("settings.active_model"), $0) } ?? pending
    }

    private func slotProviderBinding(_ name: String) -> Binding<String> {
        Binding(get: { slots[name]?.value.provider ?? "" },
                set: { newProvider in
                    let prevProvider = slots[name]?.value.provider ?? ""
                    slots[name, default: Draft(SlotValue())].value.provider = newProvider
                    if newProvider.isEmpty {
                        slots[name, default: Draft(SlotValue())].value.model = ""
                        commitSlots()
                        return
                    }
                    if newProvider != prevProvider {
                        let row = providers.value.first { $0.id == newProvider }
                        let available = row.map { Self.modelNames($0.models) } ?? []
                        let currentModel = trimmed(slots[name]?.value.model ?? "")
                        if !available.contains(currentModel) {
                            slots[name, default: Draft(SlotValue())].value.model = available.first ?? ""
                        }
                        if let row, discoveredByProvider[newProvider] == nil {
                            Task { await discoverModelsForSlot(row) }
                        }
                    }
                    commitSlots()
                })
    }

    /// 选了服务商但还没填模型名时先不存（不然会把这个用途清空）。
    private func commitSlots() {
        let edited = slots.filter { $0.value.isEdited }
        guard !edited.isEmpty else { return }
        if edited.values.contains(where: { !$0.value.provider.isEmpty && trimmed($0.value.model).isEmpty }) { return }
        autosave("slots") { try await saveSlots() }
    }

    private func slotBinding(_ name: String, _ part: WritableKeyPath<SlotValue, String>) -> Binding<String> {
        Binding(get: { slots[name]?.value[keyPath: part] ?? "" },
                set: { slots[name, default: Draft(SlotValue())].value[keyPath: part] = $0 })
    }

    private func configuredSlot(_ name: String, in settings: JSONValue) -> SlotValue {
        let pending = settings["models.pending_\(name)"]
        let configured = pending?.objectValue != nil ? pending : settings["models.slots"]?[name]
        return SlotValue(provider: configured?["provider"]?.stringValue ?? "",
                         model: configured?["model"]?.stringValue ?? "")
    }

    /// "a, b，c" → ["a", "b", "c"]：逗号（中英文）或换行分隔，去空、去重，最多 20 个。
    static func modelNames(_ text: String) -> [String] {
        var seen = Set<String>()
        return text.split(whereSeparator: { $0 == "," || $0 == "，" || $0 == "\n" })
            .map { $0.trimmingCharacters(in: .whitespaces) }
            .filter { !$0.isEmpty && seen.insert($0).inserted }
            .prefix(20).map { String($0.prefix(200)) }
    }

    /// 存整张服务商表、单价和刚填的 key（账号窗口点"保存"或"删除"时调用）。
    private func saveProviders() async throws {
        let rows = providers.value
        // Preserve historical prices for providers that aren't currently configured.
        var prices = model.settings["models.prices"]?.objectValue ?? [:]
        for p in rows {
            let input = p.inputPrice.trimmingCharacters(in: .whitespacesAndNewlines)
            let output = p.outputPrice.trimmingCharacters(in: .whitespacesAndNewlines)
            let currency = p.currency.trimmingCharacters(in: .whitespacesAndNewlines).uppercased()
            if input.isEmpty && output.isEmpty && currency.isEmpty {
                prices.removeValue(forKey: p.id)
                continue
            }
            guard let inPrice = parsePrice(input), let outPrice = parsePrice(output),
                  currency.range(of: "^[A-Z]{3}$", options: .regularExpression) != nil else {
                throw ClientActionError(key: "settings.bad_price")
            }
            prices[p.id] = .object(["input_per_mtok": .double(inPrice), "output_per_mtok": .double(outPrice),
                                    "currency": .string(currency)])
        }
        let list: [JSONValue] = rows.map { p in
            var o: [String: JSONValue] = ["id": .string(p.id), "kind": .string(p.kind),
                                          "context_size": .int(Int64(p.contextSize) ?? 0)]
            o["base_url"] = p.baseURL.isEmpty ? .null : .string(p.baseURL)
            if let tokens = p.maxOutputTokens { o["max_output_tokens"] = .int(Int64(tokens)) }
            let names = Self.modelNames(p.models)
            if !names.isEmpty { o["models"] = .array(names.map { .string($0) }) }
            return .object(o)
        }
        _ = try await model.call("settings.set", ["key": .string("models.providers"), "value": .array(list)])
        _ = try await model.call("settings.set", ["key": .string("models.prices"), "value": .object(prices)])
        for i in rows.indices {
            let price = prices[rows[i].id]
            providers.value[i].inputPrice = priceText(price?["input_per_mtok"])
            providers.value[i].outputPrice = priceText(price?["output_per_mtok"])
            providers.value[i].currency = price?["currency"]?.stringValue ?? ""
        }
        var failed = false
        for i in rows.indices {
            providers.value[i].keyError = nil
            guard !rows[i].key.isEmpty else { continue }
            guard isValidSecretSuffix(rows[i].id) else {          // 钥匙串的名字规则比设置严：先挡住，不然 key 悄悄丢了
                providers.value[i].keyError = t("settings.bad_name"); failed = true; continue
            }
            do {
                _ = try await model.call("secret.set", ["name": .string("model:\(rows[i].id)"), "value": .string(rows[i].key)])
                providers.value[i].key = ""                       // 存完清空
            } catch {
                providers.value[i].keyError = errorText(error); failed = true
            }
        }
        if failed { throw SaveIncomplete() }
        providers = Draft(providers.value)                        // 存好了：这就是新的"已保存"值
    }

    /// 存改过的模型用途（自动保存）。
    private func saveSlots() async throws {
        let selected = slots.filter { $0.value.isEdited }.mapValues(\.value)
        guard !selected.isEmpty else { return }
        let fresh = try await model.call("settings.get")
        // 保留后端 schema 必填的 screen 槽位，避免只发 work/background 时触发 'screen' is a required property
        var slotValue: [String: JSONValue] = [
            "screen": fresh["models.slots"]?["screen"] ?? .null,
        ]
        var saved: [String: SlotValue] = [:]
        for name in slotNames {
            let slot = selected[name] ?? configuredSlot(name, in: fresh)
            let isEmpty = slot.provider.isEmpty || trimmed(slot.model).isEmpty
            saved[name] = isEmpty ? SlotValue() : SlotValue(provider: slot.provider, model: trimmed(slot.model))
            slotValue[name] = isEmpty ? .null
                : .object(["provider": .string(slot.provider), "model": .string(trimmed(slot.model))])
        }
        // Stage a model evaluation only after the provider configuration and credentials have been saved.
        _ = try await model.call("settings.set", ["key": .string("models.slots"), "value": .object(slotValue)])
        slots = saved.mapValues(Draft.init)
    }

    // ---- 2. 通讯（飞书 + 邮箱） ----

    private var communicationsSection: some View {
        VStack(alignment: .leading, spacing: 22) {
            feishuSection
            mailSection
        }
    }

    // ---- 2a. 飞书 ----

    private var feishuSection: some View {
        let secretSaved = present("feishu:app_secret")
        let appId = model.settings["channels.feishu.app_id"]?.stringValue ?? ""
        let summary = [appId.isEmpty ? t("settings.not_set") : appId,
                       secretSaved ? t("settings.key_saved_short") : nil].compactMap { $0 }.joined(separator: " · ")
        return SettingsGroup(title: t("settings.feishu"), status: saveStates["feishu"]) {
            SettingsRow(label: t("settings.feishu_bot")) {
                Toggle(t("settings.feishu_bot"), isOn: Binding(
                    get: { model.settings["channels.feishu.enabled"]?.boolValue ?? false },
                    set: { on in
                        autosave("feishu") { try await setSetting("channels.feishu.enabled", .bool(on)) }
                    }
                ))
                .labelsHidden()
                .toggleStyle(.switch)
                .controlSize(.small)
            }
            SettingsDivider()
            SettingsNavRow(label: t("settings.feishu_credentials"), value: summary) {
                feishuAppId.revert()
                feishuSecret = ""
                sheetError = nil
                feishuSheetOpen = true
            }
            SettingsDivider()
            SettingsRow(label: t("settings.feishu_binding"), detail: feishuMessage) {
                Button(t("settings.bind_feishu")) { run(beginBinding) }
                    .buttonStyle(ToolbarPillButtonStyle())
            }
        }
        .sheet(isPresented: $feishuSheetOpen) { feishuSheet }
    }

    private var feishuSheet: some View {
        let secretSaved = present("feishu:app_secret")
        return SettingsSheet(
            title: t("settings.feishu_credentials"), error: sheetError, saving: sheetSaving,
            canSave: feishuAppId.isEdited || !feishuSecret.isEmpty,
            onCancel: { feishuAppId.revert(); feishuSecret = ""; feishuSheetOpen = false },
            onSave: saveFeishuSheet
        ) {
            SettingsInput(title: "App ID", text: $feishuAppId.value)
            SettingsInput(title: "App Secret", text: $feishuSecret,
                          prompt: secretSaved ? t("settings.key_saved") : nil, secure: true)
        }
    }

    private func saveFeishuSheet() {
        sheetSaving = true
        sheetError = nil
        Task {
            defer { sheetSaving = false }
            do {
                if feishuAppId.isEdited {
                    try await setSetting("channels.feishu.app_id", .string(trimmed(feishuAppId.value)))
                    feishuAppId = Draft(trimmed(feishuAppId.value))
                }
                if !feishuSecret.isEmpty {
                    _ = try await model.call("secret.set", ["name": .string("feishu:app_secret"), "value": .string(feishuSecret)])
                    feishuSecret = ""
                }
                feishuSheetOpen = false
            } catch {
                sheetError = errorText(error)
            }
            try? await model.resyncNow()
        }
    }

    private func beginBinding() async throws {
        feishuMessage = nil
        do {
            _ = try await model.call("feishu.begin_binding")
            feishuMessage = t("settings.binding_started")
        } catch let e as RPCError where e.message == "feishu disabled" || e.message == "feishu not started" {
            // 和首页提醒卡里同样的原因
            let reasons = model.health?.problems ?? []
            feishuMessage = e.message == "feishu disabled" ? t("settings.feishu_disabled")
                : (reasons.isEmpty ? t("settings.feishu_not_started") : reasons.joined(separator: "\n"))
        }
    }

    // ---- 3. 邮箱 ----

    private var mailSection: some View {
        SettingsGroup(title: t("settings.mail_accounts"), footer: mails.value.isEmpty ? t("settings.no_mail") : nil,
                      footerIsHint: false) {
            ForEach(mails.value, id: \.rowId) { row in
                SettingsNavRow(label: row.name.isEmpty ? t("settings.mail_account") : row.name,
                               value: mailSummary(row)) { openMail(row) }
                SettingsDivider()
            }
            SettingsLinkRow(title: t("settings.add_mail"), icon: "plus", chevron: false) { openMail(nil) }
        }
        .sheet(isPresented: $mailSheetOpen) { mailSheet }
    }

    private func mailSummary(_ row: MailRow) -> String {
        [row.username.isEmpty || row.username == row.name ? nil : row.username,
         t("import.drawer.\(row.drawer)"),
         present("mail:\(row.name)") ? t("settings.key_saved_short") : nil].compactMap { $0 }.joined(separator: " · ")
    }

    private func openMail(_ row: MailRow?) {
        mailDraft = row ?? MailRow()
        mailIsNew = row == nil
        sheetError = nil
        mailSheetOpen = true
    }

    private var mailSheet: some View {
        let row = mailDraft
        let codeSaved = !mailIsNew && present("mail:\(row.name)")
        return SettingsSheet(
            title: mailIsNew ? t("settings.add_mail") : (row.name.isEmpty ? t("settings.mail_account") : row.name),
            error: sheetError, saving: sheetSaving, canSave: !trimmed(row.name).isEmpty,
            onDelete: mailIsNew ? nil : { confirmDeleteAccount = true },
            onCancel: { mails.revert(); mailSheetOpen = false },
            onSave: saveMailSheet
        ) {
            HStack(alignment: .top, spacing: 12) {
                SettingsInput(title: t("settings.mail_name"), text: $mailDraft.name)
                SettingsInput(title: t("settings.mail_user"), text: $mailDraft.username)
            }
            SettingsDropdown(title: t("settings.mail.drawer"), selection: $mailDraft.drawer,
                             options: ["personal", "work"].map { .init(id: $0, title: t("import.drawer.\($0)")) })
            HStack(alignment: .top, spacing: 12) {
                SettingsInput(title: t("settings.imap_host"), text: $mailDraft.imapHost)
                SettingsInput(title: "IMAP \(t("settings.port"))", text: $mailDraft.imapPort)
                    .frame(width: 92)
            }
            HStack(alignment: .top, spacing: 12) {
                SettingsInput(title: t("settings.smtp_host"), text: $mailDraft.smtpHost)
                SettingsInput(title: "SMTP \(t("settings.port"))", text: $mailDraft.smtpPort)
                    .frame(width: 92)
            }
            SettingsInput(title: t("settings.mail_code"), text: $mailDraft.code,
                          prompt: codeSaved ? t("settings.key_saved") : nil, secure: true)
        }
        .confirmationDialog(t("settings.remove_confirm"), isPresented: $confirmDeleteAccount) {
            Button(t("settings.remove"), role: .destructive) { deleteMailSheet() }
            Button(t("common.cancel"), role: .cancel) {}
        }
    }

    private func saveMailSheet() {
        let draft = mailDraft
        if let i = mails.value.firstIndex(where: { $0.rowId == draft.rowId }) {
            mails.value[i] = draft
        } else {
            mails.value.append(draft)
        }
        sheetSaving = true
        sheetError = nil
        Task {
            defer { sheetSaving = false }
            do {
                try await saveMail()
                mailSheetOpen = false
            } catch {
                if let saved = mails.value.first(where: { $0.rowId == draft.rowId }) { mailDraft = saved }
                sheetError = mailDraft.codeError ?? errorText(error)
            }
            try? await model.resyncNow()
        }
    }

    private func deleteMailSheet() {
        let rowId = mailDraft.rowId
        mails.value.removeAll { $0.rowId == rowId }
        sheetSaving = true
        sheetError = nil
        Task {
            defer { sheetSaving = false }
            do {
                try await saveMail()
                mailSheetOpen = false
            } catch {
                sheetError = errorText(error)
            }
            try? await model.resyncNow()
        }
    }

    private func saveMail() async throws {
        let rows = mails.value
        let list: [JSONValue] = rows.map { m in
            .object(["name": .string(m.name), "imap_host": .string(m.imapHost), "imap_port": .int(Int64(m.imapPort) ?? 0),
                     "smtp_host": .string(m.smtpHost), "smtp_port": .int(Int64(m.smtpPort) ?? 0),
                     "username": .string(m.username), "drawer": .string(m.drawer)])
        }
        _ = try await model.call("settings.set", ["key": .string("mail.accounts"), "value": .array(list)])
        var failed = false
        for i in rows.indices {
            mails.value[i].codeError = nil
            guard !rows[i].code.isEmpty else { continue }
            guard isValidSecretSuffix(rows[i].name) else {
                mails.value[i].codeError = t("settings.bad_name"); failed = true; continue
            }
            do {
                _ = try await model.call("secret.set", ["name": .string("mail:\(rows[i].name)"), "value": .string(rows[i].code)])
                mails.value[i].code = ""
            } catch {
                mails.value[i].codeError = errorText(error); failed = true
            }
        }
        if failed { throw SaveIncomplete() }
    }

    // ---- 4. 任务与习惯 ----

    private var automationSection: some View {
        VStack(alignment: .leading, spacing: 22) {
            SettingsGroup(title: t("settings.budget.fallback"), footer: t("settings.budget.fallback_hint"),
                          status: saveStates["fallback"]) {
                SettingsRow(label: t("settings.price_in")) {
                    PillField(title: t("settings.price_in"), text: $fallbackPrice.value.input, width: 120,
                              onCommit: commitFallback)
                }
                SettingsDivider()
                SettingsRow(label: t("settings.price_out")) {
                    PillField(title: t("settings.price_out"), text: $fallbackPrice.value.output, width: 120,
                              onCommit: commitFallback)
                }
            }

            SettingsGroup(title: t("settings.caps.title"), status: saveStates["caps"]) {
                SettingsRow(label: t("settings.caps.minutes")) {
                    PillField(title: t("settings.caps.minutes"), text: $taskLimits.value.minutes, width: 120,
                              onCommit: commitCaps)
                }
                SettingsDivider()
                SettingsRow(label: t("settings.caps.calls")) {
                    PillField(title: t("settings.caps.calls"), text: $taskLimits.value.calls, width: 120, onCommit: commitCaps)
                }
            }

            SettingsGroup(title: t("settings.quiet.title"), footer: t("settings.quiet.hint"), status: saveStates["quiet"]) {
                SettingsRow(label: t("settings.quiet.start")) {
                    PillField(title: t("settings.quiet.start"), text: $quietHours.value.start, prompt: "HH:mm",
                              width: 100, monospaced: true, onCommit: commitQuiet)
                }
                SettingsDivider()
                SettingsRow(label: t("settings.quiet.end")) {
                    PillField(title: t("settings.quiet.end"), text: $quietHours.value.end, prompt: "HH:mm",
                              width: 100, monospaced: true, onCommit: commitQuiet)
                }
            }

            SettingsGroup(title: t("settings.habits.title"), status: saveStates["habits"]) {
                SettingsRow(label: t("settings.habits.paused")) {
                    Toggle(t("settings.habits.paused"), isOn: Binding(
                        get: { habitLearning.value.paused },
                        set: { habitLearning.value.paused = $0; commitHabits() }
                    ))
                    .labelsHidden()
                    .toggleStyle(.switch)
                    .controlSize(.small)
                }
            }

            SettingsGroup(title: t("settings.habits.exclude")) {
                ForEach(Array(habitTypes.enumerated()), id: \.element) { index, kind in
                    if index > 0 { SettingsDivider() }
                    SettingsRow(label: t("settings.habits.type.\(kind)")) {
                        Toggle(t("settings.habits.type.\(kind)"), isOn: excludedHabitType(kind))
                            .labelsHidden()
                            .toggleStyle(.switch)
                            .controlSize(.small)
                    }
                }
            }
        }
    }

    private func commitFallback() { if fallbackPrice.isEdited { autosave("fallback", saveFallbackPrice) } }
    private func commitCaps() { if taskLimits.isEdited { autosave("caps", saveTaskLimits) } }
    private func commitQuiet() { if quietHours.isEdited { autosave("quiet", saveQuietHours) } }
    private func commitHabits() { if habitLearning.isEdited { autosave("habits", saveHabitLearning) } }

    /// 自动保存：标题右边显示"保存中 / 已保存"，出错时卡片下面显示原因；改过的输入框内容保留（Draft）。
    /// 和 run() 不同，这里不把整页设成不可用，免得正在打字的输入框丢焦点。
    private func autosave(_ key: String, _ body: @escaping @MainActor () async throws -> Void) {
        saveStates[key] = .saving
        Task {
            do {
                try await body()
                saveStates[key] = .saved
                try? await model.resyncNow()
                try? await Task.sleep(for: .seconds(1.6))
                if saveStates[key] == .saved {
                    withAnimation(reduceMotion ? nil : .easeOut(duration: 0.25)) { saveStates[key] = nil }
                }
            } catch {
                saveStates[key] = .failed(errorText(error))
                try? await model.resyncNow()
            }
        }
    }

    private func excludedHabitType(_ kind: String) -> Binding<Bool> {
        Binding(get: { habitLearning.value.excluded.contains(kind) }, set: { exclude in
            if exclude { habitLearning.value.excluded.insert(kind) }
            else { habitLearning.value.excluded.remove(kind) }
            commitHabits()
        })
    }

    private func saveFallbackPrice() async throws {
        guard let input = positivePrice(fallbackPrice.value.input), let output = positivePrice(fallbackPrice.value.output) else {
            throw ClientActionError(key: "settings.budget.fallback_invalid")
        }
        try await setSetting("budget.fallback_price", .object(["input_per_mtok": .double(input), "output_per_mtok": .double(output)]))
        fallbackPrice = Draft(FallbackPriceDraft(input: priceText(.double(input)), output: priceText(.double(output))))
    }

    private func saveTaskLimits() async throws {
        // 费用不设上限了（只记账），设置里不再显示；原值照样带回去，服务端格式还要这一项
        let cost = positivePrice(taskLimits.value.cost) ?? 20
        guard let minutes = Int64(trimmed(taskLimits.value.minutes)), (1...1440).contains(minutes),
              let calls = Int64(trimmed(taskLimits.value.calls)), (10...5000).contains(calls) else {
            throw ClientActionError(key: "settings.caps.invalid")
        }
        try await setSetting("limits.task_default", .object(["cost": .double(cost), "minutes": .int(minutes), "tool_calls": .int(calls)]))
        taskLimits = Draft(TaskLimitDraft(cost: priceText(.double(cost)), minutes: String(minutes), calls: String(calls)))
    }

    private func saveQuietHours() async throws {
        let start = trimmed(quietHours.value.start), end = trimmed(quietHours.value.end)
        let hhmm = "^(?:[01][0-9]|2[0-3]):[0-5][0-9]$"
        guard start.range(of: hhmm, options: .regularExpression) != nil,
              end.range(of: hhmm, options: .regularExpression) != nil else {
            throw ClientActionError(key: "settings.quiet.invalid")
        }
        try await setSetting("quiet.hours", .object(["start": .string(start), "end": .string(end)]))
        quietHours = Draft(QuietHoursDraft(start: start, end: end))
    }

    private func saveHabitLearning() async throws {
        let learning = habitLearning.value
        let excluded = habitTypes.filter { learning.excluded.contains($0) }.map(JSONValue.string)
        try await setSetting("habits.learning", .object(["paused": .bool(learning.paused), "off_types": .array(excluded)]))
        habitLearning = Draft(learning)
    }

    private func setSetting(_ key: String, _ value: JSONValue) async throws {
        _ = try await model.call("settings.set", ["key": .string(key), "value": value])
    }

    private func trimmed(_ text: String) -> String {
        text.trimmingCharacters(in: .whitespacesAndNewlines)
    }

    private func positivePrice(_ text: String) -> Double? {
        guard let value = parsePrice(trimmed(text)), value > 0 else { return nil }
        return value
    }

    private var weeklySection: some View {
        VStack(alignment: .leading, spacing: 22) {
            SettingsGroup(title: t("settings.weekly.schedule"), status: saveStates["weekly"]) {
                SettingsRow(label: t("settings.weekly.weekday")) {
                    PillDropdown(title: t("settings.weekly.weekday"), selection: Binding(
                        get: { weeklyAt.value.weekday },
                        set: { weeklyAt.value.weekday = $0; commitWeekly() }
                    ), options: (0...6).map { .init(id: String($0), title: t("weekday.\($0)")) }, width: 120)
                }
                SettingsDivider()
                SettingsRow(label: t("settings.weekly.time")) {
                    PillField(title: t("settings.weekly.time"), text: $weeklyAt.value.time, prompt: "20:00",
                              width: 100, monospaced: true, onCommit: commitWeekly)
                }
            }

            SettingsGroup(title: t("settings.weekly.last_title")) {
                if let weeklyLast {
                    ForEach(Array(weeklyLast.runs.enumerated()), id: \.element.id) { index, runItem in
                        if index > 0 { SettingsDivider() }
                        SettingsRow(label: "\(t("import.drawer.\(runItem.drawer)")) · \(runItem.week)",
                                    detail: runItem.status) {
                            if let fin = runItem.finishedAt {
                                Text(formatActionTimestamp(fin, locale: model.lang))
                                    .font(.system(size: 12))
                                    .foregroundStyle(.secondary)
                            }
                        }
                    }
                    if !weeklyLast.runs.isEmpty { SettingsDivider() }
                    if weeklyLast.changes.isEmpty {
                        SettingsRow(label: t("settings.weekly.no_changes"))
                            .foregroundStyle(.secondary)
                    } else {
                        ForEach(Array(weeklyLast.changes.enumerated()), id: \.element.id) { index, ch in
                            if index > 0 { SettingsDivider() }
                            SettingsRow(label: "#\(ch.n)  \(ch.text)", detail: weeklyUndoMessages[ch.id]) {
                                if ch.undone {
                                    StatusPill(text: t("settings.weekly.undone"), muted: true)
                                } else {
                                    Button(t("settings.weekly.undo")) { undoWeeklyChange(ch.id) }
                                        .buttonStyle(ToolbarPillButtonStyle())
                                        .disabled(weeklyBusyIds.contains(ch.id))
                                }
                            }
                        }
                    }
                } else {
                    SettingsRow(label: t("settings.loading")) { ProgressView().controlSize(.small) }
                }
                SettingsDivider()
                SettingsLinkRow(title: t("import.refresh"), icon: "arrow.clockwise", chevron: false) {
                    Task { await refreshWeeklyLast() }
                }
            }
        }
    }

    private func commitWeekly() { if weeklyAt.isEdited { autosave("weekly", saveWeeklySchedule) } }

    private func saveWeeklySchedule() async throws {
        guard let weekday = Int(weeklyAt.value.weekday), (0...6).contains(weekday) else {
            throw ClientActionError(key: "settings.weekly.invalid")
        }
        let hhmm = "^(?:[01][0-9]|2[0-3]):[0-5][0-9]$"
        let timeStr = trimmed(weeklyAt.value.time)
        guard timeStr.range(of: hhmm, options: .regularExpression) != nil else {
            throw ClientActionError(key: "settings.weekly.invalid")
        }
        try await setSetting("weekly.at", .object(["weekday": .int(Int64(weekday)), "time": .string(timeStr)]))
        weeklyAt = Draft(WeeklyScheduleDraft(weekday: String(weekday), time: timeStr))
    }

    private func refreshWeeklyLast() async {
        guard model.canSend else { weeklyLast = nil; return }
        weeklyLast = await model.store.weeklyLast(drawer: nil)
    }

    private func undoWeeklyChange(_ changeId: Int) {
        guard !weeklyBusyIds.contains(changeId) else { return }
        weeklyBusyIds.insert(changeId)
        Task {
            defer { weeklyBusyIds.remove(changeId) }
            let result = await model.store.undoTidy(changeId)
            switch result {
            case "undone":
                weeklyUndoMessages[changeId] = t("settings.weekly.undone")
            case "already":
                weeklyUndoMessages[changeId] = t("settings.weekly.undo_already")
            case "stale":
                weeklyUndoMessages[changeId] = t("settings.weekly.undo_stale")
            default:
                weeklyUndoMessages[changeId] = t("action.failed")
            }
            await refreshWeeklyLast()
            await model.refreshHome()
        }
    }

    // ---- 5. 管理（背景颜色 + 界面语言 + 诊断） ----

    private var managementSection: some View {
        VStack(alignment: .leading, spacing: 22) {
            hintsSection
            appearanceSection
            languageSection
            testSection
        }
    }

    /// 一键显示 / 隐藏整个客户端里的功能说明（灰色小字）
    private var hintsSection: some View {
        SettingsGroup(title: t("settings.hints.title"), footer: t("settings.hints.footer")) {
            SettingsRow(label: t("settings.hints.show")) {
                Toggle(t("settings.hints.show"), isOn: $showFeatureHints)
                    .labelsHidden()
                    .toggleStyle(.switch)
                    .controlSize(.small)
            }
        }
    }

    private var appearanceSection: some View {
        let theme = WorkspaceThemeStore.shared
        var options = WorkspaceBackgroundPreset.all.map { SettingsDropdown.Option(id: $0.id, title: t($0.labelKey)) }
        if theme.activePresetId == nil { options.append(.init(id: "custom", title: t("settings.bg.custom"))) }
        let selection = Binding<String>(
            get: { theme.activePresetId ?? "custom" },
            set: { id in
                if let preset = WorkspaceBackgroundPreset.all.first(where: { $0.id == id }) { theme.selectPreset(preset) }
            }
        )
        return SettingsGroup(title: t("settings.bg.title"), footer: t("settings.bg.desc")) {
            SettingsRow(label: t("settings.bg.glass"), detail: t("settings.bg.glass_detail"), detailIsHint: true) {
                Toggle(t("settings.bg.glass"), isOn: Binding(get: { theme.glass }, set: { theme.glass = $0 }))
                    .labelsHidden()
                    .toggleStyle(.switch)
                    .controlSize(.small)
            }
            if theme.glass {
                SettingsDivider()
                SettingsRow(label: t("settings.bg.glass_color"), detail: t("settings.bg.glass_color_detail"),
                            detailIsHint: true) {
                    Toggle(t("settings.bg.glass_color"), isOn: Binding(get: { theme.glassColor },
                                                                       set: { theme.glassColor = $0 }))
                        .labelsHidden()
                        .toggleStyle(.switch)
                        .controlSize(.small)
                }
            }
            SettingsDivider()
            SettingsRow(label: t("settings.bg.preset")) {
                PillDropdown(title: t("settings.bg.preset"), selection: selection, options: options, width: 170,
                             leading: { id in AnyView(presetSwatch(id, theme: theme)) })
            }
            SettingsDivider()
            SettingsRow(label: t("settings.bg.custom")) {
                HStack(spacing: 8) {
                    ColorPicker("", selection: Binding(get: { theme.pickerColor }, set: { theme.setCustomColor($0) }),
                                supportsOpacity: false)
                        .labelsHidden()
                    Text(theme.isDefault ? "—" : theme.customHex)
                        .font(.system(size: 13, design: .monospaced))
                        .foregroundStyle(.secondary)
                }
                .padding(.leading, 4)
                .padding(.trailing, 12)
                .frame(minHeight: 30)
                .background(WorkspaceStyle.surfaceMuted, in: Capsule())
            }
            if !theme.isDefault {
                SettingsDivider()
                SettingsLinkRow(title: t("settings.bg.reset")) { theme.reset() }
            }
        }
    }

    private func presetSwatch(_ id: String, theme: WorkspaceThemeStore) -> some View {
        let fill: Color = WorkspaceBackgroundPreset.all.first(where: { $0.id == id })
            .map { Color(.sRGB, red: $0.swatchRGB.0, green: $0.swatchRGB.1, blue: $0.swatchRGB.2, opacity: 1) }
            ?? theme.pickerColor
        return Circle()
            .fill(fill)
            .frame(width: 14, height: 14)
            .overlay { Circle().strokeBorder(WorkspaceStyle.lineStrong, lineWidth: 0.75) }
            .accessibilityHidden(true)
    }

    // ---- 5b. 界面语言 ----

    private var languageSection: some View {
        let options: [LanguageOption] = {
            if let languages = model.settings["languages_available"]?.arrayValue {
                let parsed = languages.compactMap(LanguageOption.init)
                if !parsed.isEmpty { return parsed }
            }
            return [
                LanguageOption(id: "zh-Hans", name: t("settings.language.zh")),
                LanguageOption(id: "en", name: t("settings.language.en")),
            ]
        }()

        return SettingsGroup(title: t("settings.language_group"), status: saveStates["language"]) {
            SettingsRow(label: t("settings.language")) {
                PillDropdown(title: t("settings.language"), selection: Binding(
                    get: { model.lang },
                    set: { id in
                        guard id != model.lang else { return }
                        autosave("language") { try await setSetting("ui.language", .string(id)) }
                    }
                ), options: options.map { .init(id: $0.id, title: $0.name) }, width: 150)
            }
        }
    }

    // ---- 4. 本机文件夹 ----

    private var foldersSection: some View {
        VStack(alignment: .leading, spacing: 22) {
            if !folderProblems.isEmpty {
                VStack(alignment: .leading, spacing: 6) {
                    ForEach(folderProblems.indices, id: \.self) { idx in
                        Text(folderProblems[idx].text)
                            .font(.system(size: 12.5))
                            .foregroundStyle(.red)
                    }
                }
                .padding(12)
                .frame(maxWidth: .infinity, alignment: .leading)
                .background(Color.red.opacity(0.08), in: RoundedRectangle(cornerRadius: 10))
            }

            SettingsGroup(title: t("settings.folders.list"), footer: t("settings.folders.hint")) {
                if folders.isEmpty {
                    SettingsRow(label: t("settings.folders.empty"))
                        .foregroundStyle(.secondary)
                    SettingsDivider()
                }
                ForEach(folders) { item in
                    folderRow(item)
                    SettingsDivider()
                }
                SettingsLinkRow(title: t("settings.folders.add"), icon: "plus", chevron: false) { addFolders() }
            }
        }
    }

    private func folderRow(_ item: FolderItem) -> some View {
        VStack(alignment: .leading, spacing: 0) {
            SettingsRow(label: item.path) {
                HStack(spacing: 8) {
                    PillDropdown(title: t("settings.folders.drawer"), selection: drawerBinding(for: item.path),
                                 options: ["work", "personal"].map { .init(id: $0, title: t("import.drawer.\($0)")) },
                                 width: 96)
                    PillDropdown(title: t("settings.folders.access"), selection: accessBinding(for: item.path),
                                 options: ["read", "write"].map { .init(id: $0, title: t("folders.access.\($0)")) },
                                 width: 104)
                    Button(role: .destructive) {
                        let next = folders.filter { $0.path != item.path }
                        Task { await saveFolders(next) }
                    } label: {
                        Image(systemName: "trash")
                            .font(.system(size: 12, weight: .medium))
                            .frame(width: 26, height: 26)
                            .contentShape(.rect)
                    }
                    .buttonStyle(.plain)
                    .foregroundStyle(.secondary)
                    .help(t("settings.remove"))
                    .accessibilityLabel(t("settings.remove"))
                }
            }
            .help(item.path)

            if let problem = folderProblemText(item) {
                HStack(spacing: 10) {
                    Text(problem)
                        .font(.system(size: 12))
                        .foregroundStyle(.red)
                        .frame(maxWidth: .infinity, alignment: .leading)
                    if item.problem == "denied" {
                        Button(t("settings.folders.open_settings")) {
                            if let url = URL(string: "x-apple.systempreferences:com.apple.preference.security?Privacy_AllFiles") {
                                NSWorkspace.shared.open(url)
                            }
                        }
                        .buttonStyle(ToolbarPillButtonStyle())
                    }
                }
                .padding(.horizontal, 16)
                .padding(.bottom, 10)
            }
        }
    }

    private func folderProblemText(_ item: FolderItem) -> String? {
        switch item.problem {
        case "denied": String(format: t("settings.folders.denied"), item.python ?? "python3")
        case "missing": t("settings.folders.missing")
        case "not_dir": t("settings.folders.not_dir")
        default: nil
        }
    }

    private func drawerBinding(for path: String) -> Binding<String> {
        Binding(
            get: { folders.first(where: { $0.path == path })?.drawer ?? "work" },
            set: { nextDrawer in
                guard let idx = folders.firstIndex(where: { $0.path == path }),
                      folders[idx].drawer != nextDrawer else { return }
                var updated = folders
                updated[idx].drawer = nextDrawer
                Task { await saveFolders(updated) }
            }
        )
    }

    private func accessBinding(for path: String) -> Binding<String> {
        Binding(
            get: { folders.first(where: { $0.path == path })?.access ?? "read" },
            set: { nextAccess in
                guard let idx = folders.firstIndex(where: { $0.path == path }),
                      folders[idx].access != nextAccess else { return }
                var updated = folders
                updated[idx].access = nextAccess
                Task { await saveFolders(updated) }
            }
        )
    }

    private func addFolders() {
        let panel = NSOpenPanel()
        panel.canChooseDirectories = true
        panel.canChooseFiles = false
        panel.allowsMultipleSelection = true
        guard panel.runModal() == .OK else { return }
        let picked = panel.urls.map(\.path)
        Task {
            var next = folders
            var added = false
            for path in picked where !next.contains(where: { $0.path == path }) {
                let problem = await model.store.checkFolder(path)
                next.append(FolderItem(
                    path: path,
                    drawer: "work",
                    access: "read",
                    problem: problem,
                    python: next.first?.python
                ))
                added = true
            }
            if added {
                await saveFolders(next)
            }
        }
    }

    private func refreshFolders() async {
        folders = await model.store.folders()
    }

    private func saveFolders(_ next: [FolderItem]) async {
        let previous = folders
        folders = next
        busy = true
        defer { busy = false }
        let problems = await model.store.setFolders(next)
        if problems.isEmpty {
            folderProblems = []
            folders = await model.store.folders()
        } else {
            folderProblems = problems
            folders = previous
        }
    }

    // ---- 6. 测试与急停 ----

    private var testSection: some View {
        VStack(alignment: .leading, spacing: 22) {
            SettingsGroup(title: t("settings.tools")) {
                SettingsRow(label: t("settings.card_test_title")) {
                    Button(t("settings.test_card")) {
                        run { _ = try await model.call("debug.card_test") }
                    }
                    .buttonStyle(ToolbarPillButtonStyle())
                }
            }

            SettingsGroup(title: t("settings.connection_info")) {
                SettingsRow(label: t("settings.connection_state")) {
                    StatusPill(
                        text: t(model.connected ? "workspace.connected" : "workspace.disconnected"),
                        showDot: true,
                        dotFilled: model.connected,
                        muted: !model.connected
                    )
                }
                SettingsDivider()
                SettingsRow(label: t("settings.api_version")) {
                    Text("v\(clientAPIVersion)")
                        .font(.system(size: 12.5, design: .monospaced))
                        .foregroundStyle(.secondary)
                }
            }
        }
    }

    // ---- 共用 ----

    /// 做一件事；成功后整份重读（首页、时间线、设置都按控制服务的新状态和新语言）
    private func run(_ body: @escaping @MainActor () async throws -> Void) {
        message = nil
        busy = true
        Task {
            defer { busy = false }
            do {
                try await body()
            } catch {
                message = errorText(error)
            }
            try? await model.resyncNow()                  // 部分存好了也重读；改过没存好的那几块由 Draft 留着
        }
    }

    private func errorText(_ error: Error) -> String {
        if error is SaveIncomplete { return t("settings.save_incomplete") }
        if let e = error as? RPCError {
            switch e.message {
            case "keychain pending": return t("settings.key_pending")
            case "keychain locked": return t("settings.key_locked")
            default: return e.message
            }
        }
        return model.errorText(error)
    }

    private var priceLocale: Locale { Locale(identifier: model.lang) }

    private func priceText(_ value: JSONValue?) -> String {
        switch value {
        case .int(let number): return String(number)
        case .double(let number):
            if let whole = Int64(exactly: number) { return String(whole) }
            let decimal = priceLocale.decimalSeparator ?? "."
            return String(number).replacingOccurrences(of: ".", with: decimal)
        default: return ""
        }
    }

    private func parsePrice(_ text: String) -> Double? {
        let decimal = priceLocale.decimalSeparator ?? "."
        guard let number = Double(text.replacingOccurrences(of: decimal, with: ".")),
              number.isFinite, number >= 0 else { return nil }
        return number
    }
}

private struct LanguageOption: Identifiable {
    let id: String
    let name: String

    init(id: String, name: String) {
        self.id = id
        self.name = name
    }

    init?(_ json: JSONValue) {
        guard let id = json["id"]?.stringValue, let name = json["name"]?.stringValue else { return nil }
        self.id = id
        self.name = name
    }
}

/// 设置存好了，但有一行的 key 或授权码没存上（那一行下面有原因）
struct SaveIncomplete: Error {}
