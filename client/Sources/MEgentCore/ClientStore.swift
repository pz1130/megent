import Foundation

public typealias RPCCall = @Sendable (String, [String: JSONValue]) async throws -> JSONValue

public enum ClientStoreError: Error, Sendable {
    case invalidResponse
    case invalidHome
    case invalidChatPage
}

/// 界面显示的数据只从这里来。每次（重新）连上调 connected()；每条推送调 receive()。
public actor ClientStore {
    public static let chatPageSize = 50
    public private(set) var home: JSONValue = .null
    public private(set) var homeInvalid = false
    public private(set) var timeline: [JSONValue] = []          // 和 chat.list 一样，最新的在前
    public private(set) var settings: JSONValue = .null
    public private(set) var convRows: [ConvRow] = []
    public private(set) var personas: [Persona] = []
    public var firstPersona: Persona? { personas.first(where: \.first) ?? personas.first }
    public var copyMeActive: Bool { home["copyme"].flatMap(CopyMeStatus.init)?.active ?? false }
    public var copyMePersonaId: String? { home["copyme"].flatMap(CopyMeStatus.init)?.personaId }
    public var importStatus: ImportStatus? { home["import"].flatMap(ImportStatus.init) }
    /// 主聊天顶部"去导入"提示：服务端算好（没点过忽略、也从没做完过一次导入）
    public var importPrompt: Bool { home["import_prompt"]?.boolValue ?? false }
    private var generation = 0
    private var syncing = false
    private var buffered: [RPCNotification] = []
    private var homeRequest = 0
    private var settingsRequest = 0
    private var conversationRequest = 0
    private var personaRequest = 0
    private let call: RPCCall
    public init(call: @escaping RPCCall) { self.call = call }

    public func connected() async throws {
        generation += 1
        homeRequest += 1                                         // 之前发出去还没回来的首页、设置刷新一律作废
        settingsRequest += 1
        conversationRequest += 1
        personaRequest += 1
        let gen = generation
        let conversationTicket = conversationRequest
        let personaTicket = personaRequest
        syncing = true; buffered = []
        let h: JSONValue, c: JSONValue, s: JSONValue
        let conversations: [ConvRow]
        let loadedPersonas: [Persona]
        do {
            h = try await readHome()
            do {
                c = try await call("chat.list", ["limit": .int(Int64(Self.chatPageSize))])
            } catch let error as RPCError where error.message == "quarantine" {
                c = .array([])
            }
            s = try await call("settings.get", [:])
            if let version = h["api_version"]?.intValue, version != clientAPIVersion {
                conversations = []
                loadedPersonas = []
            } else {
                conversations = try await readConversations()
                loadedPersonas = try await readPersonas()
            }
        } catch {
            if gen == generation {                               // 同步失败：不再暂存，把暂存的推送用到现有数据上，由调用方过 2 秒重试
                if error is ClientStoreError { homeInvalid = true }
                syncing = false
                let pending = buffered; buffered = []
                await applyAll(pending)
            }
            throw error
        }
        guard gen == generation else { return }                 // 这期间又重连了：旧连接的快照丢掉
        home = h; timeline = c.arrayValue ?? []; settings = s
        homeInvalid = false
        if conversationTicket == conversationRequest { convRows = conversations }
        if personaTicket == personaRequest { personas = loadedPersonas }
        let pending = buffered
        buffered = []; syncing = false
        await applyAll(pending)
    }

    public func receive(_ n: RPCNotification) async {
        if syncing { buffered.append(n); return }
        await applyAll([n])
    }

    /// 按顺序应用推送；需要的话各重读一次首页、设置
    private func applyAll(_ ns: [RPCNotification]) async {
        var refreshHome = false, refreshSettings = false, refreshConversations = false, refreshPersonas = false
        for n in ns {
            if n.method == "settings.changed" { refreshSettings = true }   // 例如钥匙串晚到的写入完成了（Task 29）
            else if n.method == "personas.changed" { refreshPersonas = true }
            else {
                let changed = apply(n)
                refreshHome = refreshHome || changed.home
                refreshConversations = refreshConversations || changed.conversations
            }
        }
        if refreshHome { await reloadHome() }
        if refreshSettings { await reloadSettings() }
        if refreshConversations { _ = await conversations() }
        if refreshPersonas { await reloadPersonas() }
    }

    private func apply(_ n: RPCNotification) -> (home: Bool, conversations: Bool) {
        switch n.method {
        case "chat.appended":
            guard let item = n.params["item"], let key = Self.key(item),
                  !timeline.contains(where: { Self.key($0) == key }) else { return (false, false) }
            timeline.insert(item, at: 0)
            let affectsHome = item["task_id"]?.stringValue != nil || item["card"]?["status"]?.stringValue == "open"
            return (affectsHome, true)
        case "card.updated":
            guard let cid = n.params["card_id"] else { return (true, true) }
            timeline = timeline.map { item in
                guard case .object(var o) = item, case .object(var card)? = o["card"], card["card_id"] == cid else { return item }
                card["status"] = n.params["status"] ?? .null
                card["answered_via"] = n.params["answered_via"] ?? .null     // 第十八轮审阅：在哪儿答的也要跟着变
                o["card"] = .object(card); return .object(o)
            }
            return (true, true)
        case "home.changed":
            return (true, true)
        default:
            return (false, false)
        }
    }

    public func reloadHome() async {
        homeRequest += 1
        let mine = homeRequest, gen = generation
        do {
            let h = try await readHome()
            guard mine == homeRequest && gen == generation else { return }
            home = h
            homeInvalid = false
            if h["health"]?["problems"]?.arrayValue?.contains(where: {
                $0["text_key"]?.stringValue == "health.quarantine"
            }) == true {
                timeline = []
                convRows = []
            }
        } catch is ClientStoreError {
            if mine == homeRequest && gen == generation { homeInvalid = true }
        } catch {
            return
        }
    }

    private func readHome() async throws -> JSONValue {
        let home = try await call("home.get", [:])
        func isUsable(_ response: JSONValue) -> Bool {
            guard let version = response["api_version"]?.intValue, version > 0 else { return false }
            return version != clientAPIVersion || HomeV3(response) != nil
        }
        if isUsable(home) { return home }
        guard let retry = try? await call("home.get", [:]), isUsable(retry) else {
            throw ClientStoreError.invalidHome
        }
        return retry
    }

    private func reloadSettings() async {
        settingsRequest += 1
        let mine = settingsRequest, gen = generation
        guard let s = try? await call("settings.get", [:]) else { return }
        if mine == settingsRequest && gen == generation { settings = s }
    }

    public static func key(_ item: JSONValue) -> String? {
        if let id = item["id"]?.stringValue { return id.isEmpty ? nil : id }
        guard let who = item["who"]?.stringValue, let id = item["id"]?.intValue else { return nil }
        return "\(who):\(id)"
    }

    private func readConversations() async throws -> [ConvRow] {
        do {
            let data = try await call("conv.list", [:])
            return data["conversations"]?.arrayValue?.compactMap(ConvRow.init) ?? []
        } catch let error as RPCError where error.message == "quarantine" {
            return []
        }
    }

    public func conversations() async -> [ConvRow] {
        if let version = home["api_version"]?.intValue, version != clientAPIVersion { return [] }
        conversationRequest += 1
        let ticket = conversationRequest, gen = generation
        if let rows = try? await readConversations(), ticket == conversationRequest, gen == generation {
            convRows = rows
        }
        return convRows
    }

    private func readPersonas() async throws -> [Persona] {
        do {
            let data = try await call("persona.list", [:])
            return data["personas"]?.arrayValue?.compactMap(Persona.init) ?? []
        } catch let error as RPCError where error.message == "quarantine" {
            return []
        }
    }

    public func reloadPersonas() async {
        if let version = home["api_version"]?.intValue, version != clientAPIVersion { return }
        personaRequest += 1
        let ticket = personaRequest, gen = generation
        if let loaded = try? await readPersonas(), ticket == personaRequest, gen == generation {
            personas = loaded
        }
    }

    public func createPersona(name: String, about: String = "") async throws -> Persona {
        let data = try await call("persona.create", ["name": .string(name), "about": .string(about)])
        guard let persona = Persona(data) else { throw ClientStoreError.invalidResponse }
        return persona
    }

    public func updatePersona(id: String, name: String? = nil, about: String? = nil, shareWork: Bool? = nil) async throws -> Persona {
        var params: [String: JSONValue] = ["id": .string(id)]
        if let name { params["name"] = .string(name) }
        if let about { params["about"] = .string(about) }
        if let shareWork { params["share_work"] = .bool(shareWork) }
        let data = try await call("persona.update", params)
        guard let persona = Persona(data) else { throw ClientStoreError.invalidResponse }
        return persona
    }

    public func movePersona(id: String, delta: Int) async throws {
        _ = try await call("persona.move", ["id": .string(id), "delta": .int(Int64(delta))])
    }

    public func deletePersona(id: String) async throws {
        _ = try await call("persona.delete", ["id": .string(id)])
    }

    public func startCopyMe(personaId: String) async throws {
        _ = try await call("copyme.start", ["persona_id": .string(personaId)])
    }

    public func endCopyMe() async throws {
        _ = try await call("copyme.end", [:])
    }

    public func chatList(conversation: String? = nil, beforeId: String? = nil) async -> [ChatItem] {
        (try? await chatPage(conversation: conversation, beforeId: beforeId)) ?? []
    }

    public func chatPage(conversation: String? = nil, beforeId: String? = nil) async throws -> [ChatItem] {
        var params: [String: JSONValue] = ["limit": .int(Int64(Self.chatPageSize))]
        if let conversation { params["conversation"] = .string(conversation) }
        if let beforeId { params["before_id"] = .string(beforeId) }
        let data = try await call("chat.list", params)
        guard let raw = data.arrayValue else { throw ClientStoreError.invalidChatPage }
        let page = raw.compactMap(ChatItem.init)
        guard page.count == raw.count else { throw ClientStoreError.invalidChatPage }
        return page
    }

    public func taskDetail(_ id: String) async -> TaskDetail? {
        guard let data = try? await call("task.get", ["task_id": .string(id)]) else { return nil }
        return TaskDetail(data)
    }

    public func pauseTask(_ id: String) async -> Bool { await action("task.pause", ["task_id": .string(id)]).ok }
    public func resumeTask(_ id: String) async -> Bool { await action("task.resume", ["task_id": .string(id)]).ok }
    public func stopTask(_ id: String) async -> Bool { await action("task.stop", ["task_id": .string(id)]).ok }
    public func undoTask(_ id: String, redo: Bool = false) async -> (ok: Bool, reasonKey: String?) {
        await action("task.undo", ["task_id": .string(id), "redo": .bool(redo)])
    }
    public func pauseAll() async -> (ok: Bool, reasonKey: String?) { await action("pause.all", [:]) }
    public func continueAll() async -> (ok: Bool, reasonKey: String?) { await action("continue.all", [:]) }

    public func notes(drawer: String? = nil) async -> [NoteRow] {
        let params = drawer.map { ["drawer": JSONValue.string($0)] } ?? [:]
        guard let data = try? await call("notes.list", params) else { return [] }
        return data["notes"]?.arrayValue?.compactMap(NoteRow.init) ?? []
    }
    public func voidNote(_ id: String) async -> Bool { await action("notes.void", ["note_id": .string(id)]).ok }
    public func deleteNote(_ id: String) async -> Bool { await action("notes.delete", ["note_id": .string(id)]).ok }
    /// 新建一条经验；失败时返回后台给的 reason_key（例如 notes.err.auth），连不上时为 nil。
    public func createNote(drawer: String, topic: String, content: String) async -> (ok: Bool, reasonKey: String?) {
        await action("notes.create", ["drawer": .string(drawer), "topic": .string(topic), "content": .string(content)])
    }
    public func restoreNote(id: String, baseVersion: Int) async -> (ok: Bool, reasonKey: String?) {
        await action("notes.restore", ["note_id": .string(id), "base_version": .int(Int64(baseVersion))])
    }
    public func updateNote(id: String, topic: String, content: String, baseVersion: Int) async -> (ok: Bool, reasonKey: String?) {
        await action("notes.update", ["note_id": .string(id), "topic": .string(topic), "content": .string(content),
                                      "base_version": .int(Int64(baseVersion))])
    }

    public func schedules(scheduleId: String? = nil) async -> [ScheduleRow] {
        let params = scheduleId.map { ["schedule_id": JSONValue.string($0)] } ?? [:]
        guard let data = try? await call("schedules.list", params) else { return [] }
        return data["schedules"]?.arrayValue?.compactMap(ScheduleRow.init) ?? []
    }
    public func pauseSchedule(_ id: String) async -> Bool {
        await action("schedules.pause", ["schedule_id": .string(id)]).ok
    }
    public func resumeSchedule(_ id: String) async -> Bool {
        await action("schedules.resume", ["schedule_id": .string(id)]).ok
    }
    public func deleteSchedule(_ id: String) async -> Bool {
        await action("schedules.delete", ["schedule_id": .string(id)]).ok
    }

    public func send(text: String, files: [URL] = [], taskId: String? = nil, replyTo: Int? = nil,
                     newConversation: Bool = false, personaId: String? = nil, copymePersona: String? = nil,
                     clientMessageId: String = UUID().uuidString) async throws
        -> (taskId: String?, conversation: String?) {
        var params: [String: JSONValue] = ["text": .string(text), "client_msg_id": .string(clientMessageId),
                                           "files": .array(files.map { .string($0.path) }),
                                           "new_conversation": .bool(newConversation)]
        if let taskId { params["task_id"] = .string(taskId) }
        if let replyTo { params["reply_to"] = .int(Int64(replyTo)) }
        if let personaId { params["persona_id"] = .string(personaId) }
        // 控制服务要的是正在复制的那个人格的编号（字符串），不是开关
        if let copymePersona { params["copyme"] = .string(copymePersona) }
        let data = try await call("chat.send", params)
        return (data["task_id"]?.stringValue, data["conversation"]?.stringValue)
    }

    public func prompts() async -> PromptList? {
        guard let data = try? await call("prompts.list", [:]) else { return nil }
        return PromptList(data)
    }

    public func prompt(_ itemId: String, version: String? = nil) async -> PromptDetail? {
        var params: [String: JSONValue] = ["item_id": .string(itemId)]
        if let version { params["version"] = .string(version) }
        guard let data = try? await call("prompts.get", params) else { return nil }
        return PromptDetail(data)
    }

    public func savePrompt(_ itemId: String, parts: [String: String], baseVersion: String) async -> PromptSaveResult {
        guard let data = try? await call("prompts.save", ["item_id": .string(itemId),
            "parts": .object(parts.mapValues(JSONValue.string)), "base_version": .string(baseVersion)]) else { return .failed }
        if data["ok"]?.boolValue == true, let version = data["version"]?.stringValue { return .saved(version: version) }
        if data["reason_key"]?.stringValue == "prompts.conflict" { return .conflict }
        if let raw = data["errors"]?.arrayValue {
            let errors = raw.compactMap(PromptPartError.init)
            if errors.count == raw.count { return .invalid(errors) }
        }
        return .failed
    }

    public func usePrompt(_ itemId: String, version: String) async -> Bool {
        await action("prompts.use", ["item_id": .string(itemId), "version": .string(version)]).ok
    }
    public func useTaskSet(_ version: String) async -> Bool {
        await action("prompts.set_use", ["version": .string(version)]).ok
    }
    public func discardTaskSet() async -> Bool { await action("prompts.discard", [:]).ok }
    public func retestTaskSet() async -> Bool { await action("prompts.retest", [:]).ok }

    public func folders() async -> [FolderItem] {
        guard let data = try? await call("folders.list", [:]) else { return [] }
        return data["items"]?.arrayValue?.compactMap(FolderItem.init) ?? []
    }

    public func setFolders(_ items: [FolderItem]) async -> [FolderProblem] {
        do {
            let data = try await call("folders.set", ["items": .array(items.map(\.jsonObject))])
            if data["ok"]?.boolValue == true { return [] }
            if let raw = data["problems"]?.arrayValue {
                let decoded = raw.compactMap(FolderProblem.init)
                if !decoded.isEmpty { return decoded }
            }
            return [FolderProblem(key: "folders.err.save", text: "Failed to save folders.")]
        } catch let error as RPCError {
            return [FolderProblem(key: "folders.err.save", text: error.message)]
        } catch {
            return [FolderProblem(key: "folders.err.save", text: error.localizedDescription)]
        }
    }

    public func checkFolder(_ path: String) async -> String? {
        guard let data = try? await call("folders.check", ["path": .string(path)]) else { return nil }
        return data["problem"]?.stringValue
    }

    // ---- Stage 3 ----

    public func actionDetail(_ id: Int) async -> ActionDetail? {
        guard let data = try? await call("action.detail", ["action_id": .int(Int64(id))]) else { return nil }
        return ActionDetail(data)
    }

    public func ledger(since: String? = nil, drawer: String? = nil) async -> [LedgerItem] {
        var params: [String: JSONValue] = [:]
        if let since { params["since"] = .string(since) }
        if let drawer { params["drawer"] = .string(drawer) }
        guard let data = try? await call("ledger.list", params) else { return [] }
        return data["items"]?.arrayValue?.compactMap(LedgerItem.init) ?? []
    }

    public func undoWriteback(_ actionId: Int) async -> WritebackUndoResult? {
        try? await undoWritebackResult(actionId)
    }

    public func undoWritebackResult(_ actionId: Int) async throws -> WritebackUndoResult {
        let data = try await call("writeback.undo", ["action_id": .int(Int64(actionId))])
        guard let result = WritebackUndoResult(data) else { throw ClientStoreError.invalidHome }
        return result
    }

    public func letGoList() async -> [LetGoItem] {
        guard let data = try? await call("letgo.list", [:]) else { return [] }
        return data["items"]?.arrayValue?.compactMap(LetGoItem.init) ?? []
    }

    public func revokeLetGo(_ id: String) async -> Bool {
        await action("letgo.revoke", ["id": .string(id)]).ok
    }

    public func connectors() async -> [ConnectorItem] {
        guard let data = try? await call("connectors.list", [:]) else { return [] }
        return data["items"]?.arrayValue?.compactMap(ConnectorItem.init) ?? []
    }

    public func setConnectorSecret(id: String, name: String, value: String) async -> (ok: Bool, authorizeCard: String?) {
        guard let result = try? await setConnectorSecretThrowing(id: id, name: name, value: value) else {
            return (false, nil)
        }
        return result
    }

    public func setConnectorSecretThrowing(
        id: String,
        name: String,
        value: String
    ) async throws -> (ok: Bool, authorizeCard: String?) {
        let data = try await call("connectors.set_secret", [
            "id": .string(id),
            "name": .string(name),
            "value": .string(value),
        ])
        return (data["ok"]?.boolValue ?? false, data["authorize_card"]?.stringValue)
    }

    public func setConnectorTier(id: String, function: String, tier: Int) async -> Bool {
        await action("connectors.set_tier", [
            "id": .string(id),
            "function": .string(function),
            "tier": .int(Int64(tier)),
        ]).ok
    }

    public func removeConnector(_ id: String) async -> Bool {
        await action("connectors.remove", ["id": .string(id)]).ok
    }

    public func weeklyLast(drawer: String? = nil) async -> WeeklyLast? {
        var params: [String: JSONValue] = [:]
        if let drawer { params["drawer"] = .string(drawer) }
        guard let data = try? await call("weekly.last", params) else { return nil }
        return WeeklyLast(data)
    }

    public func undoTidy(_ changeId: Int) async -> String? {
        guard let data = try? await call("weekly.undo", ["change_id": .int(Int64(changeId))]) else { return nil }
        return data["result"]?.stringValue
    }

    public func answerCard(_ id: String, text: String) async -> Bool {
        guard let data = try? await call("card.answer", [
            "card_id": .string(id),
            "option_id": .string("__text__"),
            "text": .string(text),
        ]) else { return false }
        return data["accepted"]?.boolValue ?? false
    }

    // MARK: - Stage 4 (agent's computer)

    public func computerStatus() async -> ComputerStatus? {
        guard let data = try? await call("computer.status", [:]) else { return nil }
        return ComputerStatus(data)
    }

    public func enableComputer(_ on: Bool) async throws -> Bool {
        let data = try await call("computer.enable", ["on": .bool(on)])
        return data["enabled"]?.boolValue ?? on
    }

    public func setComputerApps(_ apps: [ComputerApp]) async -> Bool {
        (try? await call("settings.set", [
            "key": .string("computer.apps"),
            "value": .array(apps.map { $0.toJSON() }),
        ])) != nil
    }

    public func setBrowser(_ bundleId: String) async throws -> SetBrowserResult {
        let data = try await call("computer.set_browser", ["bundle_id": .string(bundleId)])
        return SetBrowserResult(data)
    }

    public func setBrowserMode(_ mode: String) async throws -> Bool {
        let data = try await call("computer.set_browser_mode", ["mode": .string(mode)])
        return data["enabled"]?.boolValue ?? false
    }

    public func browserWindows() async throws -> BrowserSharing {
        let data = try await call("computer.browser_windows", [:])
        guard let listing = BrowserSharing(data) else {
            throw ClientStoreError.invalidResponse
        }
        return listing
    }

    /// Pick the window every task uses (nil removes it).
    public func shareBrowser(selectionId: String?) async throws {
        _ = try await call("computer.share_browser", ["selection_id": selectionId.map(JSONValue.string) ?? .null])
    }

    public func takeover(taskId: String? = nil) async -> String? {
        var params: [String: JSONValue] = [:]
        if let taskId { params["task_id"] = .string(taskId) }
        guard let data = try? await call("computer.takeover", params) else { return nil }
        return data["key"]?.stringValue
    }

    public func handback(taskId: String? = nil) async -> String? {
        var params: [String: JSONValue] = [:]
        if let taskId { params["task_id"] = .string(taskId) }
        guard let data = try? await call("computer.handback", params) else { return nil }
        return data["key"]?.stringValue
    }

    public func cardImage(cardId: String) async -> Data? {
        guard let data = try? await call("card.image", ["card_id": .string(cardId)]),
              let b64 = data["png"]?.stringValue, !b64.isEmpty
        else { return nil }
        return Data(base64Encoded: b64)
    }

    public func policyCommands() async -> [[String]] {
        guard let data = try? await call("computer.policy_commands", [:]),
              let list = data["commands"]?.arrayValue
        else { return [] }
        return list.compactMap { row in
            row.arrayValue?.compactMap(\.stringValue)
        }
    }

    // ---- 会话：从列表里删掉（归档）、恢复；存储 ----

    /// Delete conversations from the list (they stay archived). Running work in them is stopped first.
    public func deleteConversations(_ ids: [String]) async -> (ok: Bool, reasonKey: String?) {
        await action("conv.delete", ["conv_ids": .array(ids.map(JSONValue.string))])
    }

    public func deletedConversations() async throws -> [DeletedConversation] {
        let data = try await call("conv.deleted", [:])
        return (data["conversations"]?.arrayValue ?? []).compactMap(DeletedConversation.init)
    }

    public func restoreConversation(_ id: String) async -> Bool {
        await action("conv.restore", ["conv_id": .string(id)]).ok
    }

    public func storageUsage() async throws -> StorageUsage {
        let data = try await call("storage.usage", [:])
        guard let usage = StorageUsage(data) else { throw ClientStoreError.invalidResponse }
        return usage
    }

    public func cleanStorage() async throws -> StorageCleanResult {
        let data = try await call("storage.clean", [:])
        guard let result = StorageCleanResult(data) else { throw ClientStoreError.invalidResponse }
        return result
    }

    private func action(_ method: String, _ params: [String: JSONValue]) async -> (ok: Bool, reasonKey: String?) {
        guard let data = try? await call(method, params) else { return (false, nil) }
        return (data["ok"]?.boolValue ?? false, data["reason_key"]?.stringValue)
    }
}

public enum ConnectorLogin: Sendable {
    case open(URL, String), elsewhere, needsClient
}

public extension ClientStore {
    private func record<R: Stage5Record>(_ json: JSONValue, _: R.Type) throws -> R {
        guard let value = R(json) else { throw ClientStoreError.invalidResponse }
        return value
    }
    private func rows<R: Stage5Record>(_ json: JSONValue, _: R.Type) throws -> [R] {
        guard let values = json["items"]?.arrayValue else { throw ClientStoreError.invalidResponse }
        return try values.map { try record($0, R.self) }
    }
    func connectorsV8() async throws -> [ConnectorItemV8] {
        let response = try await call("connectors.list", [:])
        return try rows(response, ConnectorItemV8.self)
    }

    func connectorEvents(id: String) async throws -> [ConnectorEvent] {
        let response = try await call("connectors.events", ["id": .string(id)])
        return try rows(response, ConnectorEvent.self)
    }

    func registrySearch(_ query: String) async throws -> [RegistryHit] {
        let response = try await call("connectors.registry_search", ["query": .string(query)])
        return try rows(response, RegistryHit.self)
    }

    func addFromRegistry(name: String, version: String? = nil, drawer: String) async throws -> String {
        let response = try await call("connectors.add_registry", ["name": .string(name), "version": version.map(JSONValue.string) ?? .null, "drawer": .string(drawer)])
        guard let value = response["id"]?.stringValue else { throw ClientStoreError.invalidResponse }
        return value
    }

    func pasteParse(_ text: String) async throws -> (String, [PastedItemView]) {
        let response = try await call("connectors.paste_parse", ["text": .string(text)])
        guard let id = response["paste_id"]?.stringValue else { throw ClientStoreError.invalidResponse }
        return (id, try rows(response, PastedItemView.self))
    }

    func pasteAdd(pasteId: String, index: Int, drawer: String, markArgs: [Int], unmark: [String]) async throws -> String {
        let response = try await call("connectors.paste_add", ["paste_id": .string(pasteId), "index": .int(Int64(index)), "drawer": .string(drawer), "mark_args": .array(markArgs.map { .int(Int64($0)) }), "unmark": .array(unmark.map(JSONValue.string))])
        guard let value = response["id"]?.stringValue else { throw ClientStoreError.invalidResponse }
        return value
    }

    func remoteAdd(url: String, name: String? = nil, drawer: String) async throws -> String {
        let response = try await call("connectors.remote_add", ["url": .string(url), "name": name.map(JSONValue.string) ?? .null, "drawer": .string(drawer)])
        guard let value = response["id"]?.stringValue else { throw ClientStoreError.invalidResponse }
        return value
    }

    func reprobe(id: String) async throws -> String {
        let response = try await call("connectors.reprobe", ["id": .string(id)])
        guard let value = response["state"]?.stringValue else { throw ClientStoreError.invalidResponse }
        return value
    }

    func confirmTiers(id: String, tiers: [String: Int]) async throws {
        let response = try await call("connectors.confirm_tiers", ["id": .string(id), "tiers": .object(tiers.mapValues { .int(Int64($0)) })])
        guard response["ok"]?.boolValue == true else { throw ClientStoreError.invalidResponse }
    }

    func setConnectorEnabled(id: String, _ enabled: Bool) async throws {
        let response = try await call("connectors.set_enabled", ["id": .string(id), "enabled": .bool(enabled)])
        guard response["ok"]?.boolValue == true else { throw ClientStoreError.invalidResponse }
    }

    func setFunctionEnabled(id: String, function: String, _ enabled: Bool) async throws {
        let response = try await call("connectors.set_function_enabled", ["id": .string(id), "function": .string(function), "enabled": .bool(enabled)])
        guard response["ok"]?.boolValue == true else { throw ClientStoreError.invalidResponse }
    }

    func login(id: String, local: Bool, clientId: String? = nil, clientSecret: String? = nil) async throws -> ConnectorLogin {
        let response = try await call("connectors.login", ["id": .string(id), "local": .bool(local), "client_id": clientId.map(JSONValue.string) ?? .null, "client_secret": clientSecret.map(JSONValue.string) ?? .null])
        if response["elsewhere"]?.boolValue == true { return .elsewhere }
        if response["needs_client"]?.boolValue == true { return .needsClient }
        guard let raw = response["url"]?.stringValue, let url = URL(string: raw),
              url.scheme?.lowercased() == "https", let host = response["host"]?.stringValue,
              url.host?.lowercased() == host.lowercased() else { throw ClientStoreError.invalidResponse }
        return .open(url, host)
    }

    func logout(id: String) async throws {
        let response = try await call("connectors.logout", ["id": .string(id)])
        guard response["ok"]?.boolValue == true else { throw ClientStoreError.invalidResponse }
    }

    func skills() async throws -> SkillInventory {
        let response = try await call("skills.list", [:])
        return try record(response, SkillInventory.self)
    }

    func skill(id: String) async throws -> SkillDetail {
        let response = try await call("skills.get", ["id": .string(id)])
        return try record(response, SkillDetail.self)
    }

    func setSkillEnabled(id: String, _ enabled: Bool) async throws {
        let response = try await call("skills.set_enabled", ["id": .string(id), "enabled": .bool(enabled)])
        guard response["ok"]?.boolValue == true else { throw ClientStoreError.invalidResponse }
    }

    func setSkillDrawer(id: String, drawer: String) async throws {
        let response = try await call("skills.set_drawer", ["id": .string(id), "drawer": .string(drawer)])
        guard response["ok"]?.boolValue == true else { throw ClientStoreError.invalidResponse }
    }

    func deleteSkill(id: String) async throws {
        let response = try await call("skills.delete", ["id": .string(id)])
        guard response["ok"]?.boolValue == true else { throw ClientStoreError.invalidResponse }
    }

    func importPath(_ path: String) async throws -> StagedImport {
        try staged(try await call("skills.import_path", ["path": .string(path)]))
    }

    func importURL(_ url: String) async throws -> StagedImport {
        try staged(try await call("skills.import_url", ["url": .string(url)]))
    }

    func importFetch(id: String) async throws -> (status: String, kind: String) {
        let response = try await call("skills.import_fetch", ["id": .string(id)])
        guard let status = response["status"]?.stringValue else { throw ClientStoreError.invalidResponse }
        return (status, response["kind"]?.stringValue ?? "skills")
    }

    private func staged(_ response: JSONValue) throws -> StagedImport {
        guard let id = response["id"]?.stringValue else { throw ClientStoreError.invalidResponse }
        return StagedImport(id: id, kind: response["kind"]?.stringValue ?? "skills")
    }

    func importReport(id: String, drawer: String) async throws -> SkillImportReport {
        let response = try await call("skills.import_report", ["id": .string(id), "drawer": .string(drawer)])
        return try record(response, SkillImportReport.self)
    }

    func importConfirm(id: String, drawer: String, picks: [Int], onClash: String? = nil) async throws -> [String] {
        let response = try await call("skills.import_confirm", ["id": .string(id), "drawer": .string(drawer), "picks": .array(picks.map { .int(Int64($0)) }), "on_clash": onClash.map(JSONValue.string) ?? .null])
        guard let values = response["ids"]?.arrayValue else { throw ClientStoreError.invalidResponse }
        return try values.map { guard let id = $0.stringValue else { throw ClientStoreError.invalidResponse }; return id }
    }

    func importCancel(id: String) async throws {
        let response = try await call("skills.import_cancel", ["id": .string(id)])
        guard response["ok"]?.boolValue == true else { throw ClientStoreError.invalidResponse }
    }

    func exportStart(taskId: String) async throws -> String {
        let response = try await call("skills.export_start", ["task_id": .string(taskId)])
        guard let value = response["draft_id"]?.stringValue else { throw ClientStoreError.invalidResponse }
        return value
    }

    func draft(id: String) async throws -> SkillDraftView {
        let response = try await call("skills.draft_get", ["id": .string(id)])
        return try record(response, SkillDraftView.self)
    }

    func saveDraft(id: String, files: [String: String], dropScripts: [String]) async throws {
        let response = try await call("skills.draft_save", ["id": .string(id), "files": .object(files.mapValues(JSONValue.string)), "drop_scripts": .array(dropScripts.map(JSONValue.string))])
        guard response["ok"]?.boolValue == true else { throw ClientStoreError.invalidResponse }
    }

    func generateDraft(id: String, destDir: String, confirmed: Bool) async throws -> JSONValue {
        let response = try await call("skills.draft_generate", ["id": .string(id), "dest_dir": .string(destDir), "confirmed": .bool(confirmed)])
        return response
    }

    func discardDraft(id: String) async throws {
        let response = try await call("skills.draft_discard", ["id": .string(id)])
        guard response["ok"]?.boolValue == true else { throw ClientStoreError.invalidResponse }
    }

    func installExport(id: String, drawer: String, onClash: String? = nil) async throws -> String {
        let response = try await call("skills.export_install", ["id": .string(id), "drawer": .string(drawer), "on_clash": onClash.map(JSONValue.string) ?? .null])
        guard let value = response["skill_id"]?.stringValue else { throw ClientStoreError.invalidResponse }
        return value
    }

    func deleteExport(id: String) async throws {
        let response = try await call("skills.export_delete", ["id": .string(id)])
        guard response["ok"]?.boolValue == true else { throw ClientStoreError.invalidResponse }
    }

    func pluginsList(drawer: String? = nil) async throws -> [PluginListItem] {
        var params: [String: JSONValue] = [:]
        if let drawer { params["drawer"] = .string(drawer) }
        return try rows(try await call("plugins.list", params), PluginListItem.self)
    }

    func pluginGet(id: String) async throws -> PluginDetail {
        try record(try await call("plugins.get", ["id": .string(id)]), PluginDetail.self)
    }

    func pluginMarket(id: String) async throws -> [MarketPlugin] {
        let response = try await call("plugins.market", ["id": .string(id)])
        guard let values = response["plugins"]?.arrayValue else { throw ClientStoreError.invalidResponse }
        return try values.map { try record($0, MarketPlugin.self) }
    }

    func pluginMarketPick(id: String, name: String) async throws -> String {
        let response = try await call("plugins.market_pick", ["id": .string(id), "name": .string(name)])
        guard let value = response["id"]?.stringValue else { throw ClientStoreError.invalidResponse }
        return value
    }

    func pluginReport(id: String, drawer: String) async throws -> PluginReport {
        let response = try await call("plugins.report", ["id": .string(id), "drawer": .string(drawer)])
        if let value = PluginReport(response) { return value }
        if let message = response["error"]?.stringValue, !message.isEmpty {
            throw RPCError(code: -32602, message: message)
        }
        throw ClientStoreError.invalidResponse
    }

    func pluginConfirm(id: String, drawer: String, skills: [String], connectors: [String], fills: [String: String], onClash: String? = nil) async throws -> String {
        var params: [String: JSONValue] = [
            "id": .string(id), "drawer": .string(drawer),
            "skills": .array(skills.map(JSONValue.string)),
            "connectors": .array(connectors.map(JSONValue.string)),
            "fills": .object(fills.mapValues(JSONValue.string)),
        ]
        if let onClash { params["on_clash"] = .string(onClash) }
        let response = try await call("plugins.confirm", params)
        guard let value = response["id"]?.stringValue else { throw ClientStoreError.invalidResponse }
        return value
    }

    func pluginSetEnabled(id: String, _ enabled: Bool) async throws {
        let response = try await call("plugins.set_enabled", ["id": .string(id), "enabled": .bool(enabled)])
        guard response["ok"]?.boolValue == true else { throw ClientStoreError.invalidResponse }
    }

    func pluginDeletePreview(id: String) async throws -> PluginDeletePreview {
        try record(try await call("plugins.delete_preview", ["id": .string(id)]), PluginDeletePreview.self)
    }

    func pluginDelete(id: String) async throws -> PluginDeletePreview {
        try record(try await call("plugins.delete", ["id": .string(id)]), PluginDeletePreview.self)
    }

}
