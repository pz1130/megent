import AppKit
import MEgentCore
import Observation
import SwiftUI

struct EntryJump: Equatable {
    let nonce: Int
    let conversation: String
    let itemId: String
}

/// 界面这一侧的状态。数据只从 ClientStore 来，每次变化后整份拷到 MainActor 上给 SwiftUI 用。
@MainActor @Observable
final class AppModel {
    let conn: ControlConnection
    let store: ClientStore
    /// Set only through setHome, which also parses the parts below once, instead of on every read.
    private(set) var home: JSONValue = .null
    private(set) var homeV3: HomeV3?
    private(set) var recentTasks: [RecentTask] = []
    private(set) var health: Health?
    private(set) var copyMe: CopyMeStatus?
    private(set) var importStatus: ImportStatus?
    private(set) var importPrompt = false
    private(set) var quarantined = false
    var timeline: [TimelineItem] = []
    private(set) var chatArrivals: [String: Date] = [:]
    var conversations: [ConvRow] = []
    var personas: [Persona] = []
    private(set) var activityRevision = 0
    private(set) var promptsRevision = 0
    private(set) var syncRevision = 0
    private(set) var snapshotFailed = false
    var pendingEntryJump: EntryJump?
    var settings: JSONValue = .null
    var computerStatus: ComputerStatus?
    var connected = false
    var lastCompletionAt: Date?
    @ObservationIgnored private var syncTask: Task<Void, Never>?
    @ObservationIgnored private var completionClearTask: Task<Void, Never>?
    @ObservationIgnored private var started = false
    @ObservationIgnored private var hasSyncedSnapshot = false
    @ObservationIgnored private var jumpSeq = 0

    init(conn: ControlConnection = ControlConnection()) {
        self.conn = conn
        self.store = ClientStore(call: { [conn] method, params in try await conn.call(method, params) })
    }

    var lang: String { settings["ui.language"]?.stringValue ?? "zh-Hans" }
    func t(_ key: String) -> String { UIText.t(key, lang) }

    var versionMismatch: Bool {
        if let v = home["api_version"]?.intValue { return v != clientAPIVersion }
        return false
    }
    var needsYou: [NeedsYouItem] { homeV3?.needsYou ?? [] }
    var needsYouCount: Int { homeV3?.needsYouCount ?? 0 }
    var copyMeActive: Bool { copyMe?.active ?? false }
    var copyMePersonaId: String? { copyMe?.personaId }
    var firstPersona: Persona? { personas.first(where: \.first) ?? personas.first }

    /// A new home snapshot: parsed here once. Each part is assigned only when it changed, so a view that shows,
    /// say, the health line is not redrawn because a task's progress moved.
    private func setHome(_ next: JSONValue) {
        guard next != home else { return }
        home = next
        func update<T: Equatable>(_ path: ReferenceWritableKeyPath<AppModel, T>, _ value: T) {
            if self[keyPath: path] != value { self[keyPath: path] = value }
        }
        update(\.homeV3, HomeV3(next))
        update(\.recentTasks, (next["recent"]?.arrayValue ?? []).compactMap(RecentTask.init))
        update(\.health, next["health"].flatMap(Health.init))
        update(\.copyMe, next["copyme"].flatMap(CopyMeStatus.init))
        update(\.importStatus, next["import"].flatMap(ImportStatus.init))
        update(\.importPrompt, next["import_prompt"]?.boolValue ?? false)
        update(\.quarantined, next["health"]?["problems"]?.arrayValue?.contains {
            $0["text_key"]?.stringValue == "health.quarantine"
        } ?? false)
    }
    var canSend: Bool { connected && !versionMismatch && !quarantined && !snapshotFailed }

    func start() {
        guard !started else { return }
        started = true
        let conn = self.conn
        Task { await conn.maintain() }
        Task { [weak self] in
            for await event in conn.connectionEvents {
                guard let self else { return }
                switch event {
                case .connected:
                    self.connected = true
                    self.resync()
                case .disconnected:
                    self.connected = false
                    self.hasSyncedSnapshot = false
                    self.chatArrivals.removeAll()
                    self.syncTask?.cancel()
                }
            }
        }
        Task { [weak self] in
            for await n in conn.notifications {
                guard let self else { return }
                let previousLanguage = self.lang
                let newChatItem = self.newChatItem(from: n)
                await self.store.receive(n)
                await self.pull()
                if let newChatItem, self.connected {
                    let now = Date.now
                    self.chatArrivals = self.chatArrivals.filter { now.timeIntervalSince($0.value) < 4 }
                    self.chatArrivals[newChatItem.id] = now
                }
                if ["chat.appended", "home.changed", "card.updated"].contains(n.method) {
                    self.activityRevision += 1
                }
                if ["prompts.changed", "settings.changed"].contains(n.method) { self.promptsRevision += 1 }
                if n.method == "settings.changed", self.lang != previousLanguage, self.connected {
                    self.resync()
                }
            }
        }
    }

    private func newChatItem(from notification: RPCNotification) -> TimelineItem? {
        guard connected, notification.method == "chat.appended",
              let item = notification.params["item"].flatMap(TimelineItem.init),
              !timeline.contains(where: { $0.id == item.id }) else { return nil }
        return item
    }

    /// 每次（重新）连上：同步一遍；出错就过 2 秒再来，直到成功或连接断开
    private func resync() {
        syncTask?.cancel()
        syncTask = Task { [weak self] in
            while let self, !Task.isCancelled, self.connected {
                do {
                    try await self.resyncNow()
                    return
                } catch {
                    await self.pull()
                    if self.connected && !Task.isCancelled { self.snapshotFailed = true }
                    try? await Task.sleep(nanoseconds: ControlConnection.reconnectInterval)
                }
            }
        }
    }

    /// Copies the store's state over. Runs after every push from the control service (a running task sends many),
    /// so each value is assigned only when it changed: an assignment redraws every view that reads the value.
    func pull() async {
        let nextHome = await store.home
        let nextTimeline = await store.timeline.compactMap(TimelineItem.init)
        applySnapshot(home: nextHome, timeline: nextTimeline)
        let nextSettings = await store.settings
        if settings != nextSettings { settings = nextSettings }
        let nextConversations = await store.convRows
        if conversations != nextConversations { conversations = nextConversations }
        let nextPersonas = await store.personas
        if personas != nextPersonas { personas = nextPersonas }
        if await store.homeInvalid { if !snapshotFailed { snapshotFailed = true } }
        else if nextHome["api_version"]?.intValue != nil, snapshotFailed { snapshotFailed = false }
    }

    /// 整份重读（保存设置、切换语言之后）：首页、时间线、设置都按控制服务的新状态
    func resyncNow() async throws {
        try await store.connected()
        guard !Task.isCancelled else { return }
        await pull()
        snapshotFailed = false
        syncRevision += 1
        activityRevision += 1
    }

    func refreshHome() async {
        await store.reloadHome()
        if canSend {
            _ = await store.conversations()
            await store.reloadPersonas()
            let nextComputer = await store.computerStatus()
            if computerStatus != nextComputer { computerStatus = nextComputer }
        }
        await pull()
        activityRevision += 1
    }

    func conversation(for taskId: String) async -> String? {
        if let conversation = conversations.first(where: { $0.taskIds.contains(taskId) }) {
            return conversation.id
        }
        conversations = await store.conversations()
        if let conversation = conversations.first(where: { $0.taskIds.contains(taskId) }) {
            return conversation.id
        }
        let detail = await store.taskDetail(taskId)
        return detail?.messages.first(where: { !$0.conversation.isEmpty })?.conversation
    }

    func openEntry(_ ref: String) async {
        guard canSend, ref.hasPrefix("entry:") else { return }
        let suffix = String(ref.dropFirst("entry:".count))
        guard !suffix.isEmpty else { return }
        let targetId = "you:\(suffix)"

        if let hit = timeline.first(where: { $0.id == targetId }) {
            triggerEntryJump(conversation: hit.conversation.isEmpty ? "general" : hit.conversation, itemId: targetId)
            return
        }

        if conversations.isEmpty {
            conversations = await store.conversations()
        }
        var seen = Set<String>()
        let candidateIds = (["general"] + conversations.map(\.id)).filter { seen.insert($0).inserted }

        var cursors: [(String, String?)] = []
        for convId in candidateIds {
            let page = await store.chatList(conversation: convId)
            if let hit = page.first(where: { $0.id == targetId }) {
                let dest = hit.conversation.isEmpty ? convId : hit.conversation
                triggerEntryJump(conversation: dest, itemId: targetId)
                return
            }
            cursors.append((convId, page.last?.id))
        }

        for (convId, initialCursor) in cursors {
            var before = initialCursor
            for _ in 0..<4 {
                guard let cursor = before else { break }
                let page = await store.chatList(conversation: convId, beforeId: cursor)
                if let hit = page.first(where: { $0.id == targetId }) {
                    let dest = hit.conversation.isEmpty ? convId : hit.conversation
                    triggerEntryJump(conversation: dest, itemId: targetId)
                    return
                }
                if page.count < ClientStore.chatPageSize { break }
                before = page.last?.id
            }
        }
    }

    func showSkillConversation(_ conversation: String) {
        triggerEntryJump(conversation: conversation, itemId: "")
    }

    private func triggerEntryJump(conversation: String, itemId: String) {
        jumpSeq += 1
        pendingEntryJump = EntryJump(nonce: jumpSeq, conversation: conversation, itemId: itemId)
    }

    /// 统一更新首页与时间线状态，并在已有基线快照后识别真实任务/回复完成瞬态。
    private func applySnapshot(home nextHome: JSONValue, timeline nextTimeline: [TimelineItem]?) {
        let prevWorkingIds = Set(recentTasks.filter { Self.isWorkingTaskStatus($0.status) || Self.isQueuedTaskStatus($0.status) }.map(\.id))
        let prevTopMessage = timeline.first(where: { !$0.isBindingPrompt })

        setHome(nextHome)
        if let nextTimeline, nextTimeline != timeline {
            timeline = nextTimeline
        }

        guard hasSyncedSnapshot else {
            if nextHome != .null { hasSyncedSnapshot = true }
            return
        }

        let newTopMessage = timeline.first(where: { !$0.isBindingPrompt })
        let replyArrived = newTopMessage?.id != prevTopMessage?.id && newTopMessage?.who == "it"
        let taskFinished = recentTasks.contains { prevWorkingIds.contains($0.id) && Self.isDoneTaskStatus($0.status) }
        if replyArrived || taskFinished {
            triggerCompletionEffect()
        }
    }

    private func triggerCompletionEffect() {
        let now = Date()
        lastCompletionAt = now
        completionClearTask?.cancel()
        completionClearTask = Task { [weak self] in
            try? await Task.sleep(for: .seconds(1.35))
            guard !Task.isCancelled, let self, self.lastCompletionAt == now else { return }
            self.lastCompletionAt = nil
        }
    }

    func motionState(runningAction: String? = nil, sending: Bool = false) -> MEgentMotionState {
        let hasWorkingTask = recentTasks.contains { Self.isWorkingTaskStatus($0.status) }
        if runningAction != nil || importStatus?.isActive == true || copyMeActive || hasWorkingTask {
            return .working
        }

        let visibleMessages = timeline.filter { !$0.isBindingPrompt }
        let awaitingReply = canSend && visibleMessages.first?.who == "you"
        let hasQueuedTask = recentTasks.contains { Self.isQueuedTaskStatus($0.status) }
        if sending || awaitingReply || hasQueuedTask {
            return .thinking
        }

        if let doneAt = lastCompletionAt, Date().timeIntervalSince(doneAt) < 1.35 {
            return .completed(doneAt)
        }

        if needsYouCount > 0 && !quarantined {
            return .attention
        }

        if visibleMessages.isEmpty && !quarantined {
            return .newSession
        }

        return .idle
    }

    private static func isWorkingTaskStatus(_ status: String) -> Bool {
        status == "正在做" || status == "Working on it" || status == "在核对结果" || status == "Checking results"
    }

    private static func isQueuedTaskStatus(_ status: String) -> Bool {
        status == "排着队" || status == "Queued"
    }

    private static func isDoneTaskStatus(_ status: String) -> Bool {
        status == "做完了" || status == "Done"
    }

    func openFile(_ id: Int) async throws {
        let result = try await call("file.path", ["outgoing_id": .int(Int64(id))])
        guard let path = result["path"]?.stringValue, path.hasPrefix("/"),
              NSWorkspace.shared.open(URL(fileURLWithPath: path)) else {
            throw ClientActionError(key: "chat.file_open_failed")
        }
    }

    func errorText(_ error: Error) -> String {
        if let error = error as? ClientActionError { return t(error.key) }
        if error is ConnectionError { return t("conn.disconnected") }
        if let error = error as? RPCError {
            if error.message == "quarantine" { return t("conn.quarantine") }
            if error.message == "no such file" { return t("chat.file_open_failed") }
            if error.message == "bad_name" { return t("persona.err.bad_name") }
            if error.message == "duplicate" { return t("persona.err.duplicate") }
            if error.message == "bad_about" { return t("persona.err.bad_about") }
            return error.message
        }
        return t("action.failed")
    }

    func call(_ method: String, _ params: [String: JSONValue] = [:]) async throws -> JSONValue {
        try await conn.call(method, params)
    }
}

struct ClientActionError: Error {
    let key: String
}

@MainActor
private final class MEgentAppDelegate: NSObject, NSApplicationDelegate {
    var openMainWindow: (() -> Void)?

    func applicationDidFinishLaunching(_ notification: Notification) {
        if let artwork = MEgentLogo.artwork {
            NSApplication.shared.applicationIconImage = artwork
        }
    }

    func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool {
        false
    }

    func applicationShouldHandleReopen(_ sender: NSApplication, hasVisibleWindows flag: Bool) -> Bool {
        if !flag {
            openMainWindow?()
            for window in sender.windows where window.title == "MEgent" {
                if window.isMiniaturized {
                    window.deminiaturize(nil)
                }
                window.makeKeyAndOrderFront(nil)
            }
        }
        return true
    }
}

struct MEgentApp: App {
    @NSApplicationDelegateAdaptor(MEgentAppDelegate.self) private var appDelegate
    @Environment(\.openWindow) private var openWindow
    @UIState private var model = AppModel()

    init() {
        NSApplication.shared.setActivationPolicy(.regular)     // swift run 起来时也有窗口和程序坞图标
    }

    var body: some Scene {
        Window("MEgent", id: "main") {
            RootView()
                .environment(model)
                .onAppear {
                    appDelegate.openMainWindow = { openWindow(id: "main") }
                    model.start()
                }
        }
        .windowStyle(.hiddenTitleBar)
        .defaultSize(width: 1180, height: 780)

        MenuBarStatus(model: model)
    }
}
