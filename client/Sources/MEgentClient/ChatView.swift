import AppKit
import Foundation
import OSLog
import MEgentCore
import SwiftUI
import UniformTypeIdentifiers

struct ChatView: View {
    @Environment(AppModel.self) private var model
    @Environment(\.accessibilityReduceMotion) private var reduceMotion
    let conversation: String?
    var latestTask: String? = nil
    var working = false
    var runningAction: String? = nil
    var isNew = false
    var inputDisabled = false
    var copyme = false
    var composerDisabled = false
    var copyMeActionTitle: String? = nil
    var copyMeActionBusy = false
    var copyMeActionProminent = false
    var onCopyMeAction: (() -> Void)? = nil
    var onSent: (String) -> Void = { _ in }
    var onOpenTask: (String) -> Void = { _ in }
    var onSentTask: ((String?, String?) -> Void)? = nil
    var taskDetail: TaskDetail? = nil
    var taskActions: TaskControlActions = TaskControlActions()

    @UIState private var firstPage: [TimelineItem] = []
    @UIState private var older: [TimelineItem] = []
    @UIState private var hasOlder = false
    @UIState private var loadingOlder = false
    @UIState private var loadedFirstPage = false
    @UIState private var reply: TimelineItem?
    @UIState private var historyError: String?

    @UIState private var draft = ""
    @UIState private var msgId: String?           // 网络失败重发时沿用同一个；改了内容就换新的
    @UIState private var sending = false
    @UIState private var attachments: [URL] = []
    @UIState private var receivingFiles = false
    @UIState private var dropTargeted = false
    @UIState private var error: String?
    @UIState private var atConversationEnd = true
    @UIState private var scrollToBottomTrigger = 0
    @UIState private var highlightedItemId: String?
    @UIState private var welcomePointer = WelcomePointer()
    @UIState private var welcomeSize = CGSize(width: 600, height: 420)
    @UIState private var selectedPersonaId: String? = nil
    @UIState private var composerWidth: CGFloat = 700
    @UIState private var showComposerPanel = false
    @UIState private var summaryHover = false
    @FocusState private var composerFocused: Bool

    private var effectivePersona: Persona? {
        if let id = selectedPersonaId, let found = model.personas.first(where: { $0.id == id }) {
            return found
        }
        return model.firstPersona
    }
    private let attachmentLimit = 10

    var body: some View {
        VStack(spacing: 0) {
            if let historyError, model.canSend {
                HStack(spacing: 10) {
                    WorkspaceNotice(text: historyError)
                    Button(model.t("import.retry")) { Task { await refreshHistory() } }
                        .buttonStyle(ToolbarPillButtonStyle())
                }
                .padding(.horizontal, 20)
                .padding(.top, 9)
            }
            ZStack(alignment: .bottom) {
                if model.quarantined {
                    blockedState("conn.quarantine", icon: "lock.shield")
                } else if !model.connected && messages.isEmpty {
                    blockedState("conn.disconnected", icon: "bolt.slash")
                } else if messages.isEmpty && pendingState == nil && taskDetail == nil {
                    if conversation == "general" && loadedFirstPage {
                        welcomeHero
                    } else {
                        Color.clear
                    }
                } else {
                    messageHistory
                }
            }
            .frame(maxWidth: .infinity, maxHeight: .infinity)
            .onChange(of: "\(messages.count)|\(pendingState != nil)|\(model.connected)|\(loadedFirstPage)", initial: true) { _, key in
                chatLog.notice("view conv=\(conversation ?? "nil", privacy: .public) messages|pending|connected|loaded=\(key, privacy: .public)")
            }
            .overlay {
                if showComposerPanel {          // 面板开着：点聊天区任何地方就收起
                    Color.black.opacity(0.001)
                        .onTapGesture { withAnimation(.snappy(duration: 0.2)) { showComposerPanel = false } }
                }
            }

            if let copyMeActionTitle, let onCopyMeAction {
                HStack {
                    Spacer(minLength: 0)
                    if copyMeActionProminent {
                        Button(action: onCopyMeAction) {
                            HStack(spacing: 6) {
                                if copyMeActionBusy { ProgressView().controlSize(.mini) }
                                Text(copyMeActionTitle)
                            }
                        }
                        .buttonStyle(PrimaryBrandButtonStyle(compact: true))
                        .disabled(copyMeActionBusy || !model.canSend)
                    } else {
                        Button(action: onCopyMeAction) {
                            HStack(spacing: 6) {
                                if copyMeActionBusy { ProgressView().controlSize(.mini) }
                                Text(copyMeActionTitle)
                            }
                        }
                        .buttonStyle(ToolbarPillButtonStyle())
                        .disabled(copyMeActionBusy || !model.canSend)
                    }
                }
                .frame(maxWidth: 780)
                .padding(.horizontal, 24)
                .padding(.top, 8)
                .frame(maxWidth: .infinity)
            }

            if inputDisabled {
                Text(model.t("conv.schedule_not_run"))
                    .font(.callout)
                    .foregroundStyle(.secondary)
                    .padding(16)
            } else {
                composerDock
            }
        }
        .frame(maxWidth: .infinity, maxHeight: .infinity)
        .onDrop(of: [.fileURL], isTargeted: $dropTargeted, perform: acceptDrop)
        .task(id: model.activityRevision) { await refreshHistory() }
        .onChange(of: latestTask) { msgId = nil }
    }

    private var messages: [TimelineItem] {
        (firstPage + older).filter { !$0.isBindingPrompt }
    }

    private func refreshHistory() async {
        guard let conversation, model.canSend else {
            chatLog.notice("history skip conv=\(self.conversation ?? "nil", privacy: .public) canSend=\(model.canSend)")
            return
        }
        chatLog.notice("history load conv=\(conversation, privacy: .public) rev=\(model.activityRevision) have=\(firstPage.count)")
        let page: [TimelineItem]
        do {
            page = try await model.store.chatPage(conversation: conversation)
        } catch {
            chatLog.notice("history error conv=\(conversation, privacy: .public) cancelled=\(Task.isCancelled) \(String(describing: error), privacy: .public)")
            if !Task.isCancelled { historyError = model.errorText(error) }
            return
        }
        guard !Task.isCancelled, model.canSend else {
            chatLog.notice("history dropped conv=\(conversation, privacy: .public) cancelled=\(Task.isCancelled) got=\(page.count)")
            return
        }
        chatLog.notice("history set conv=\(conversation, privacy: .public) count=\(page.count)")
        historyError = nil
        if loadedFirstPage && firstPage == page {
            return
        }
        let pageIds = Set(page.map(\.id))
        if !firstPage.isEmpty, let lastOverlap = firstPage.lastIndex(where: { pageIds.contains($0.id) }) {
            let evicted = firstPage.dropFirst(lastOverlap + 1)
            if !evicted.isEmpty {
                var seen = pageIds
                older = (Array(evicted) + older).filter { seen.insert($0.id).inserted }
            } else if !older.isEmpty {
                var seen = pageIds
                older = older.filter { seen.insert($0.id).inserted }
            }
        } else if !older.isEmpty {
            var seen = pageIds
            older = older.filter { seen.insert($0.id).inserted }
        }
        if older.isEmpty {
            hasOlder = page.count >= ClientStore.chatPageSize
        }
        firstPage = page
        loadedFirstPage = true
    }

    private func loadOlder() async {
        guard !loadingOlder, let conversation, let anchor = (older.last ?? firstPage.last)?.id else { return }
        loadingOlder = true
        defer { loadingOlder = false }
        let next: [TimelineItem]
        do {
            next = try await model.store.chatPage(conversation: conversation, beforeId: anchor)
        } catch {
            if !Task.isCancelled { historyError = model.errorText(error) }
            return
        }
        guard !Task.isCancelled, anchor == (older.last ?? firstPage.last)?.id else { return }
        historyError = nil
        var seen = Set((firstPage + older).map(\.id))
        let unseen = next.filter { seen.insert($0.id).inserted }
        older += unseen
        hasOlder = next.count >= ClientStore.chatPageSize && !unseen.isEmpty
    }

    // MARK: - Welcome Hero & Empty States

    private var welcomeHero: some View {
        ZStack {
            MNewSessionBackground(
                focused: composerFocused || hasMessage,
                pointer: welcomePointer
            )

            ScrollView {
                VStack(spacing: 24) {
                    VStack(spacing: 14) {
                        ZStack {
                            Circle()
                                .fill(
                                    RadialGradient(
                                        colors: [Color(red: 0.08, green: 0.42, blue: 0.96).opacity(0.14), .clear],
                                        center: .center,
                                        startRadius: 6,
                                        endRadius: 58
                                    )
                                )
                                .frame(width: 118, height: 118)
                            MEgentLogo(size: 62, cornerRadiusRatio: 0.24, state: .newSession)
                                .shadow(color: WorkspaceStyle.shadow, radius: 14, x: 0, y: 6)
                        }

                        VStack(spacing: 6) {
                            Text(model.t("chat.welcome_title"))
                                .font(.system(size: 22, weight: .semibold))
                                .tracking(-0.3)
                            Text(model.t("chat.empty"))
                                .font(.system(size: 13.5))
                                .foregroundStyle(.secondary)
                                .multilineTextAlignment(.center)
                        }
                    }
                    .padding(.top, 26)


                }
                .padding(.horizontal, 28)
                .padding(.vertical, 32)
                .frame(maxWidth: .infinity)
            }
        }
        .frame(maxWidth: .infinity, maxHeight: .infinity)
        .background {
            GeometryReader { geo in
                Color.clear
                    .onAppear { welcomeSize = geo.size }
                    .onChange(of: geo.size) { _, newSize in welcomeSize = newSize }
            }
        }
        .onContinuousHover(coordinateSpace: .local) { phase in
            switch phase {
            case .active(let loc):
                let w = max(1, welcomeSize.width)
                let h = max(1, welcomeSize.height)
                welcomePointer.target = CGPoint(x: loc.x / w, y: loc.y / h)
            case .ended:
                welcomePointer.target = CGPoint(x: 0.5, y: 0.5)
            }
        }
    }

    private func blockedState(_ key: String, icon: String) -> some View {
        VStack(spacing: 12) {
            WorkspaceIcon(symbol: icon, size: 48)
            Text(model.t(key))
                .font(.system(size: 13.5))
                .foregroundStyle(.secondary)
                .multilineTextAlignment(.center)
                .frame(maxWidth: 360)
        }
        .padding(32)
        .frame(maxWidth: .infinity, maxHeight: .infinity)
    }

    // MARK: - Message History

    private var pendingState: MEgentMotionState? {
        guard model.canSend else { return nil }
        if working || runningAction != nil { return .working }
        return sending ? .thinking : nil
    }

    private var taskIsActive: Bool {
        guard let state = taskDetail?.state else { return false }
        return state == "running" || state == "verifying" || state == "queued"
    }

    private func taskAvatarState(for task: TaskDetail) -> MEgentMotionState {
        switch task.state {
        case "running", "verifying": return .working
        case "queued": return .thinking
        case "waiting_answer", "waiting_approval": return .attention
        default: return .idle
        }
    }

    private var messageHistory: some View {
        let liveState = model.motionState(runningAction: runningAction, sending: sending)
        let chronological = Array(messages.reversed())
        let fileGroups = Self.fileGroups(chronological)
        let visibleItems = chronological.filter { !fileGroups.folded.contains($0.id) }
        let anchoredTaskItemId: String? = {
            guard let taskDetail, !taskIsActive else { return nil }
            let lastUserIndex = visibleItems.lastIndex { $0.who == "you" }
            let trailingStart = lastUserIndex.map { $0 + 1 } ?? 0
            guard trailingStart < visibleItems.count else { return nil }
            return visibleItems[trailingStart...].first { item in
                item.who != "you"
                    && item.routedTitle == nil
                    && (item.taskId == nil || item.taskId == taskDetail.taskId)
            }?.id
        }()
        let showTaskAtBottom: Bool = {
            guard let taskDetail else { return false }
            if taskIsActive { return true }
            if sending || anchoredTaskItemId != nil { return false }
            if conversation == "general" && taskDetail.state == "done" { return false }
            return true
        }()

        return ZStack(alignment: .bottom) {
            ChatScrollContainer(
                atEnd: $atConversationEnd,
                scrollToBottomTrigger: scrollToBottomTrigger,
                reduceMotion: reduceMotion
            ) { scroll in
                VStack(spacing: 18) {
                    if hasOlder {
                        Button {
                            let firstVisible = messages.last?.id
                            Task {
                                await loadOlder()
                                if let firstVisible { scroll.scrollTo(firstVisible, anchor: .top) }
                            }
                        } label: {
                            if loadingOlder {
                                ProgressView().controlSize(.small)
                            } else {
                                Text(model.t("chat.load_older"))
                            }
                        }
                        .buttonStyle(ToolbarPillButtonStyle())
                        .disabled(loadingOlder || !model.canSend)
                    }
                    ForEach(chronological) { item in
                        let avatarState: MEgentMotionState = {
                            if item.id == messages.first?.id, item.who != "you", case .completed = liveState {
                                return liveState
                            }
                            if item.id == anchoredTaskItemId, let taskDetail {
                                let taskState = taskAvatarState(for: taskDetail)
                                if taskState != .idle { return taskState }
                            }
                            return .idle
                        }()
                        if !fileGroups.folded.contains(item.id) {
                            messageRow(
                                item,
                                avatarState: avatarState,
                                fileGroup: fileGroups.heads[item.id],
                                attachedTask: item.id == anchoredTaskItemId ? taskDetail : nil
                            )
                                .id(item.id)
                                .padding(highlightedItemId == item.id ? 6 : 0)
                                .background(
                                    highlightedItemId == item.id
                                        ? WorkspaceStyle.tint.opacity(0.12)
                                        : Color.clear,
                                    in: RoundedRectangle(cornerRadius: 12, style: .continuous)
                                )
                        }
                    }
                    if showTaskAtBottom, let taskDetail {
                        inlineTaskRow(task: taskDetail)
                    } else if let pendingState {
                        pendingStatusRow(state: pendingState)
                    }
                    Color.clear.frame(height: 1)
                        .id("conversation-end")
                        .modifier(LegacyEndSentinel(atEnd: $atConversationEnd))
                        .accessibilityHidden(true)
                }
                .frame(maxWidth: 780)
                .padding(.horizontal, 24)
                .padding(.top, 20)
                .padding(.bottom, 16)
                .frame(maxWidth: .infinity)
                .task(id: JumpScrollKey(jump: model.pendingEntryJump, loaded: loadedFirstPage)) {
                    guard loadedFirstPage,
                          let jump = model.pendingEntryJump,
                          jump.conversation == conversation, !jump.itemId.isEmpty else { return }
                    var attempts = 0
                    while !messages.contains(where: { $0.id == jump.itemId }) && hasOlder && attempts < 10 {
                        await loadOlder()
                        attempts += 1
                    }
                    guard messages.contains(where: { $0.id == jump.itemId }) else { return }
                    withAnimation(reduceMotion ? nil : .easeOut(duration: 0.25)) {
                        scroll.scrollTo(jump.itemId, anchor: .center)
                    }
                    highlightedItemId = jump.itemId
                    try? await Task.sleep(for: .seconds(3))
                    if !Task.isCancelled && highlightedItemId == jump.itemId {
                        highlightedItemId = nil
                    }
                }
            }
            .onChange(of: messages.first?.id) {
                if atConversationEnd || messages.first?.who == "you" {
                    scrollToBottomTrigger += 1
                }
            }
            .onChange(of: pendingState != nil) {
                if pendingState != nil && atConversationEnd {
                    scrollToBottomTrigger += 1
                }
            }
            .onChange(of: showTaskAtBottom) {
                if showTaskAtBottom && atConversationEnd {
                    scrollToBottomTrigger += 1
                }
            }
            .onChange(of: taskDetail?.steps.count) {
                if showTaskAtBottom && taskIsActive && atConversationEnd {
                    scrollToBottomTrigger += 1
                }
            }

            if !atConversationEnd {
                Button {
                    scrollToBottomTrigger += 1
                } label: {
                    HStack(spacing: 5) {
                        Image(systemName: "arrow.down")
                            .font(.system(size: 11, weight: .semibold))
                        Text(model.t("chat.scroll_bottom"))
                            .font(.system(size: 12, weight: .medium))
                    }
                    .foregroundStyle(.primary)
                    .padding(.horizontal, 12)
                    .padding(.vertical, 6.5)
                    .background(WorkspaceStyle.surfaceElevated, in: Capsule())
                    .overlay {
                        Capsule().strokeBorder(WorkspaceStyle.lineStrong, lineWidth: 0.75)
                            .allowsHitTesting(false)
                    }
                    .shadow(color: WorkspaceStyle.shadow, radius: 10, x: 0, y: 3)
                }
                .buttonStyle(.plain)
                .padding(.bottom, 10)
                .transition(.opacity.combined(with: .move(edge: .bottom)))
            }
        }
    }

    /// 同一个任务同一时刻发来的好几个文件，合成一张卡片（第一条当卡片，其余的不单独画）
    static func fileGroups(_ chronological: some Sequence<TimelineItem>) -> (heads: [String: [TimelineItem]], folded: Set<String>) {
        var heads: [String: [TimelineItem]] = [:]
        var folded: Set<String> = []
        var run: [TimelineItem] = []
        func close() {
            if run.count > 1, let head = run.first {
                heads[head.id] = run
                folded.formUnion(run.dropFirst().map(\.id))
            }
            run = []
        }
        for item in chronological {
            if item.outgoingFileId != nil, let last = run.last, last.taskId == item.taskId,
               last.createdAt.prefix(19) == item.createdAt.prefix(19) {
                run.append(item)
            } else {
                close()
                if item.outgoingFileId != nil { run = [item] }
            }
        }
        close()
        return (heads, folded)
    }

    @ViewBuilder
    private func messageRow(_ item: TimelineItem, avatarState: MEgentMotionState,
                            fileGroup: [TimelineItem]? = nil,
                            attachedTask: TaskDetail? = nil) -> some View {
        if let title = item.routedTitle, let taskId = item.taskId {
            Button { onOpenTask(taskId) } label: {
                Text(String(format: model.t(item.routedNew ? "conv.routed_new" : "conv.routed"), title))
                    .font(.footnote)
                    .foregroundStyle(.secondary)
                    .frame(maxWidth: .infinity, alignment: .leading)
            }
            .buttonStyle(.plain)
        } else {
            // 鼠标移上去在时间旁边出现"复制""引用回复"；右键菜单也有同样两项
            let canReply = model.canSend && !inputDisabled && item.outgoingFileId == nil
                && (item.outgoingId != nil || !item.text.isEmpty)
            let startReply = {
                reply = item
                msgId = nil
                composerFocused = true
            }
            Row(item: item, avatarState: avatarState, arrival: model.chatArrivals[item.id],
                onReply: canReply ? startReply : nil, fileGroup: fileGroup,
                attachedTask: attachedTask, taskActions: taskActions)
                .contextMenu {
                    if let text = Row.copyText(item) {
                        Button(model.t("chat.copy")) { Row.copy(text) }
                    }
                    if canReply {
                        Button(model.t("chat.reply"), action: startReply)
                    }
                }
        }
    }

    // MARK: - Floating Composer Dock

    private var composerDock: some View {
        VStack(spacing: 0) {
            VStack(alignment: .leading, spacing: 10) {
                if let error {
                    WorkspaceNotice(text: error)
                }

                VStack(alignment: .leading, spacing: 10) {
                    if let reply {
                        HStack(spacing: 8) {
                            Label(reply.card?.prompt ?? reply.text, systemImage: "arrowshape.turn.up.left")
                                .font(.footnote)
                                .foregroundStyle(.secondary)
                                .lineLimit(1)
                            Spacer(minLength: 0)
                            Button {
                                self.reply = nil
                                msgId = nil
                            } label: {
                                Image(systemName: "xmark.circle.fill")
                            }
                            .buttonStyle(.plain)
                            .accessibilityLabel(model.t("chat.cancel_reply"))
                        }
                    }
                    if !attachments.isEmpty {
                        attachmentList
                    }

                    TextField(model.t("chat.placeholder"), text: $draft, axis: .vertical)
                        .textFieldStyle(.plain)
                        .font(.system(size: 13.5))
                        .lineLimit(1...5)
                        .focused($composerFocused)
                        .onSubmit(send)
                        .onKeyPress(keys: [.return], phases: [.down]) { press in
                            if (NSApp.keyWindow?.firstResponder as? NSTextInputClient)?.hasMarkedText() == true {
                                return .ignored
                            }
                            if press.modifiers.contains(.shift) || press.modifiers.contains(.option) {
                                return .ignored
                            }
                            send()
                            return .handled
                        }
                        .onChange(of: draft) { msgId = nil }
                        .help(model.t("chat.composer_hint"))
                        .padding(.horizontal, 4)
                        .padding(.top, 2)

                    HStack(spacing: 6) {
                        if isNew {
                            let currentName = effectivePersona?.name ?? model.firstPersona?.name ?? ""
                            Menu {
                                ForEach(model.personas) { persona in
                                    Button {
                                        selectedPersonaId = persona.id
                                        msgId = nil
                                    } label: {
                                        if persona.id == effectivePersona?.id {
                                            Label(persona.name, systemImage: "checkmark")
                                        } else {
                                            Text(persona.name)
                                        }
                                    }
                                }
                            } label: {
                                HStack(spacing: 4) {
                                    Text(String(format: model.t("persona.picker"), currentName))
                                        .font(.system(size: 12, weight: .medium))
                                        .lineLimit(1)
                                    Image(systemName: "chevron.down")
                                        .font(.system(size: 9, weight: .semibold))
                                }
                                .foregroundStyle(.primary)
                                .padding(.horizontal, 10)
                                .padding(.vertical, 5)
                                .background(WorkspaceStyle.surfaceMuted, in: Capsule())
                                .overlay {
                                    Capsule()
                                        .strokeBorder(WorkspaceStyle.line, lineWidth: 0.75)
                                        .allowsHitTesting(false)
                                }
                            }
                            .menuStyle(.button)
                            .buttonStyle(.plain)
                            .menuIndicator(.hidden)
                            .fixedSize()
                        }

                        Button(action: pickFiles) {
                            Image(systemName: "plus")
                                .font(.system(size: 13, weight: .semibold))
                                .foregroundStyle(.secondary)
                                .frame(width: 28, height: 28)
                                .background(WorkspaceStyle.surfaceMuted, in: Circle())
                                .overlay {
                                    Circle()
                                        .strokeBorder(WorkspaceStyle.line, lineWidth: 0.75)
                                        .allowsHitTesting(false)
                                }
                        }
                        .buttonStyle(.plain)
                        .accessibilityLabel(model.t("chat.attach"))
                        .help(model.t("chat.attach") + " · " + model.t("chat.drop_hint"))

                        composerSummary

                        Spacer(minLength: 4)

                        if sending {
                            ProgressView().controlSize(.small)
                        }

                        let showStopButton = taskIsActive && !hasMessage && taskActions.onStop != nil
                        Button {
                            if showStopButton {
                                taskActions.onStop?()
                            } else {
                                send()
                            }
                        } label: {
                            let active = showStopButton || (hasMessage && !receivingFiles)
                            Image(systemName: showStopButton ? "stop.fill" : "arrow.up")
                                .font(.system(size: showStopButton ? 11 : 13, weight: .bold))
                                .foregroundStyle(active ? WorkspaceStyle.onInk : Color.primary.opacity(0.45))
                                .opacity(showStopButton && taskActions.actionInFlight ? 0.5 : 1)
                                .frame(width: 30, height: 30)
                                .background(
                                    active
                                        ? AnyShapeStyle(WorkspaceStyle.primaryGradient)
                                        : AnyShapeStyle(Color.primary.opacity(0.10)),
                                    in: Circle()
                                )
                                .animation(reduceMotion ? nil : .easeOut(duration: 0.16), value: showStopButton)
                        }
                        .buttonStyle(.plain)
                        .disabled(showStopButton ? (taskActions.actionInFlight || !model.canSend) : (receivingFiles || !hasMessage))
                        .accessibilityLabel(model.t(showStopButton ? "task.page.stop" : "chat.send"))
                        .help(model.t(showStopButton ? "task.page.stop" : "chat.send"))
                    }
                }
                .padding(.horizontal, 14)
                .padding(.vertical, 12)
                .background {
                    GeometryReader { geo in
                        Color.clear
                            .onAppear { composerWidth = geo.size.width }
                            .onChange(of: geo.size.width) { _, w in composerWidth = w }
                    }
                }
                .background(WorkspaceStyle.surfaceElevated, in: RoundedRectangle(cornerRadius: 16, style: .continuous))
                .overlay {
                    RoundedRectangle(cornerRadius: 16, style: .continuous)
                        .strokeBorder(
                            dropTargeted
                                ? WorkspaceStyle.ink
                                : (composerFocused ? WorkspaceStyle.ink.opacity(0.45) : WorkspaceStyle.lineStrong),
                            style: StrokeStyle(lineWidth: dropTargeted ? 1.5 : 0.75, dash: dropTargeted ? [6, 4] : [])
                        )
                        .allowsHitTesting(false)
                }
                .shadow(color: WorkspaceStyle.shadow, radius: 14, x: 0, y: 4)
                .opacity((model.canSend && !composerDisabled) ? 1 : 0.65)
                .overlay(alignment: .top) {
                    if showComposerPanel {
                        // 零高度的框贴在发送框顶上，面板底边对齐它、往上长出去
                        composerPanel
                            .padding(.leading, 6)
                            .frame(maxWidth: .infinity, alignment: .leading)
                            .frame(height: 0, alignment: .bottom)
                            .offset(y: -10)
                            .transition(.opacity.combined(with: .scale(scale: 0.96, anchor: .bottomLeading)))
                    }
                }
            }
            .frame(maxWidth: 780)
            .padding(.horizontal, 24)
            .padding(.top, 8)
            .padding(.bottom, 16)
            .frame(maxWidth: .infinity)
        }
        .disabled(sending || composerDisabled || !model.canSend)
    }

    private var compactComposerControls: Bool {
        composerWidth < (isNew ? 640 : 540)
    }

    // MARK: - 发送框：一行小字概括 + 弹出面板（模型 / 思考 / 记忆）

    private func levelText(_ level: String) -> String {
        switch level {
        case "off": return model.t("composer.thinking.off")
        case "on": return model.t("composer.thinking.on")
        default: return model.t("composer.effort.\(level)")
        }
    }

    private var composerSummary: some View {
        let c = ComposerChoices(settings: model.settings)
        let modelName = c.nextModel?.model ?? model.t("composer.model.default_plain")
        let parts = compactComposerControls
            ? [levelText(c.thinkingLevel), model.t("composer.memory.\(c.memory)")]
            : [modelName,
               String(format: model.t("composer.summary.thinking"), levelText(c.thinkingLevel)),
               String(format: model.t("composer.summary.memory"), model.t("composer.memory.\(c.memory)"))]
        return Button {
            withAnimation(.snappy(duration: 0.22)) { showComposerPanel.toggle() }
        } label: {
            HStack(spacing: 5) {
                if compactComposerControls {
                    Image(systemName: "slider.horizontal.3")
                        .font(.system(size: 11, weight: .medium))
                }
                Text(parts.joined(separator: " · "))
                    .font(.system(size: 12, weight: .medium))
                    .lineLimit(1)
                    .truncationMode(.middle)
                if c.caps.checking {
                    ProgressView().controlSize(.mini)
                }
                Image(systemName: "chevron.down")
                    .font(.system(size: 8.5, weight: .semibold))
            }
            .foregroundStyle(showComposerPanel || summaryHover ? Color.primary : Color.secondary)
            .padding(.horizontal, 10)
            .padding(.vertical, 5)
            .background(showComposerPanel || summaryHover ? WorkspaceStyle.surfaceMuted : Color.clear, in: Capsule())
            .contentShape(Capsule())
        }
        .buttonStyle(.plain)
        .onHover { summaryHover = $0 }
        .help(model.t("composer.panel.open"))
    }

    private var composerPanel: some View {
        let c = ComposerChoices(settings: model.settings)
        return VStack(alignment: .leading, spacing: 12) {
            panelRow(model.t("composer.panel.model")) { modelMenu(c) }
            panelRow(model.t("composer.panel.thinking")) {
                SegmentPicker(options: c.levels.map { level in
                    .init(id: level, title: levelText(level),
                          enabled: level != "off" || c.caps.canDisable)
                }, selection: c.thinkingLevel) { chooseThinking($0) }
            }
            panelRow(model.t("composer.panel.memory")) {
                SegmentPicker(options: ["auto", "on", "off"].map {
                    .init(id: $0, title: model.t("composer.memory.\($0)"), enabled: true)
                }, selection: c.memory) { setTaskSetting("tasks.memory_search", $0) }
            }
            Text(model.t("composer.memory.\(c.memory)_desc"))
                .font(.system(size: 11))
                .foregroundStyle(.secondary)
                .frame(maxWidth: .infinity, alignment: .trailing)
                .featureHint()
            Divider()
            VStack(alignment: .leading, spacing: 4) {
                if c.caps.checking {
                    Label(model.t("composer.caps.checking"), systemImage: "hourglass")
                } else if c.forcedOn {
                    Label(model.t("composer.thinking.forced_on_tip"), systemImage: "info.circle")
                } else if !c.caps.canDisable {
                    Label(model.t("composer.thinking.cannot_disable"), systemImage: "info.circle")
                }
                if !c.caps.checking && !c.caps.canSetEffort {
                    Label(model.t("composer.effort.unsupported_tip"), systemImage: "info.circle")
                }
                Text(model.t("composer.panel.footer"))
                    .featureHint()
            }
            .font(.system(size: 11))
            .foregroundStyle(.secondary)
            .fixedSize(horizontal: false, vertical: true)
        }
        .background {
            Button("") { withAnimation(.snappy(duration: 0.2)) { showComposerPanel = false } }
                .keyboardShortcut(.cancelAction)       // Esc 收起（藏在背景里，不占位置）
                .opacity(0)
        }
        .padding(18)
        .frame(width: 344)
        .liquidGlass(cornerRadius: 24)
        .shadow(color: .black.opacity(0.14), radius: 22, y: 10)
    }

    private func panelRow<Content: View>(_ title: String, @ViewBuilder content: () -> Content) -> some View {
        HStack(spacing: 12) {
            Text(title)
                .font(.system(size: 12.5))
                .foregroundStyle(.secondary)
                .frame(width: 34, alignment: .leading)
            Spacer(minLength: 0)
            content()
        }
    }

    private func modelMenu(_ c: ComposerChoices) -> some View {
        let workName = c.workModel?.model
        return Menu {
            Button {
                setTaskModel(nil)
            } label: {
                let title = workName.map { String(format: model.t("composer.model.default"), $0) }
                    ?? model.t("composer.model.default_plain")
                if c.picked == nil { Label(title, systemImage: "checkmark") } else { Text(title) }
            }
            ForEach(c.providers) { group in
                Section(group.provider) {
                    ForEach(group.models) { option in
                        Button {
                            setTaskModel(option)
                        } label: {
                            if c.picked == option { Label(option.model, systemImage: "checkmark") } else { Text(option.model) }
                        }
                    }
                }
            }
            if c.providers.isEmpty {
                Text(model.t("composer.model.add_hint"))
            }
        } label: {
            HStack(spacing: 5) {
                Text(c.nextModel?.model ?? model.t("composer.model.default_plain"))
                    .font(.system(size: 12, weight: .medium))
                    .lineLimit(1)
                    .truncationMode(.middle)
                Image(systemName: "chevron.down")
                    .font(.system(size: 8.5, weight: .semibold))
            }
            .foregroundStyle(.primary)
            .padding(.horizontal, 10)
            .padding(.vertical, 5)
            .frame(maxWidth: 220)
            .liquidGlassCapsule()
        }
        .menuStyle(.button)
        .buttonStyle(.plain)
        .menuIndicator(.hidden)
        .fixedSize()
    }

    private func chooseThinking(_ level: String) {
        switch level {
        case "off":
            setTaskSetting("tasks.thinking", "off")
        case "on":
            setTaskSetting("tasks.thinking", "on")
        default:
            Task {
                _ = try? await model.call("settings.set", ["key": .string("tasks.effort"), "value": .string(level)])
                _ = try? await model.call("settings.set", ["key": .string("tasks.thinking"), "value": .string("on")])
            }
        }
    }

    private func setTaskModel(_ option: ComposerChoices.ModelOption?) {
        let value: JSONValue = option.map { .object(["provider": .string($0.provider), "model": .string($0.model)]) } ?? .null
        Task { _ = try? await model.call("settings.set", ["key": .string("tasks.model"), "value": value]) }
    }

    private func setTaskSetting(_ key: String, _ value: String) {
        Task { _ = try? await model.call("settings.set", ["key": .string(key), "value": .string(value)]) }
    }

    private var attachmentList: some View {
        ScrollView(.horizontal, showsIndicators: false) {
            HStack(spacing: 6) {
                ForEach(attachments, id: \.self) { url in
                    HStack(spacing: 6) {
                        Image(systemName: "doc.fill")
                            .font(.system(size: 11))
                            .foregroundStyle(.primary)
                        Text(url.lastPathComponent)
                            .font(.system(size: 12, weight: .medium))
                            .lineLimit(1)
                        Button {
                            attachments.removeAll { $0 == url }
                            msgId = nil
                        } label: {
                            Image(systemName: "xmark")
                                .font(.system(size: 9.5, weight: .bold))
                                .foregroundStyle(.secondary)
                                .padding(3)
                        }
                        .buttonStyle(.plain)
                        .accessibilityLabel(model.t("chat.remove_file"))
                    }
                    .padding(.leading, 9)
                    .padding(.trailing, 6)
                    .padding(.vertical, 5)
                    .background(WorkspaceStyle.surfaceMuted, in: RoundedRectangle(cornerRadius: 8, style: .continuous))
                    .overlay {
                        RoundedRectangle(cornerRadius: 8, style: .continuous)
                            .strokeBorder(WorkspaceStyle.line, lineWidth: 0.5)
                            .allowsHitTesting(false)
                    }
                }
            }
        }
        .frame(height: 30)
        .disabled(receivingFiles)
    }

    // MARK: - Actions & Drop

    private func pickFiles() {
        let panel = NSOpenPanel()
        panel.canChooseDirectories = false
        panel.allowsMultipleSelection = true
        guard panel.runModal() == .OK else { return }
        addAttachments(panel.urls)
    }

    private func addAttachments(_ urls: [URL], invalid: Bool = false, overflow: Bool = false) {
        var skipped = invalid
        var overLimit = overflow
        for url in urls {
            guard url.isFileURL, (try? url.resourceValues(forKeys: [.isRegularFileKey]).isRegularFile) == true else {
                skipped = true
                continue
            }
            let file = url.standardizedFileURL
            if attachments.contains(file) { continue }
            guard attachments.count < attachmentLimit else { overLimit = true; break }
            attachments.append(file)
            msgId = nil
        }
        error = overLimit ? model.t("chat.file_limit") : skipped ? model.t("chat.invalid_file") : nil
    }

    private var hasMessage: Bool {
        !draft.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty || !attachments.isEmpty
    }

    private func acceptDrop(_ providers: [NSItemProvider]) -> Bool {
        guard !inputDisabled, !composerDisabled, !sending, !receivingFiles, model.canSend else { return false }
        let fileProviders = providers.filter { $0.hasItemConformingToTypeIdentifier(UTType.fileURL.identifier) }
        guard !fileProviders.isEmpty else { return false }
        error = nil
        receivingFiles = true
        // Start reading all providers inside the drop handler while macOS grants access.
        let requests = fileProviders.prefix(attachmentLimit).map { provider in
            AsyncStream<URL?> { stream in
                _ = provider.loadDataRepresentation(forTypeIdentifier: UTType.fileURL.identifier) { data, _ in
                    stream.yield(data.flatMap { URL(dataRepresentation: $0, relativeTo: nil) })
                    stream.finish()
                }
            }
        }
        Task {
            defer { receivingFiles = false }
            var urls: [URL] = []
            for request in requests {
                var iterator = request.makeAsyncIterator()
                if let result = await iterator.next(), let url = result { urls.append(url) }
            }
            addAttachments(urls, invalid: urls.count != requests.count,
                           overflow: fileProviders.count > attachmentLimit)
        }
        return true
    }

    /// 复制我对话（conversation 是 "copyme:<人格编号>"）里正在复制的人格
    private var copymePersonaId: String? {
        guard copyme, let conversation, conversation.hasPrefix("copyme:") else { return nil }
        let id = String(conversation.dropFirst("copyme:".count))
        return id.isEmpty ? nil : id
    }

    /// 不在本地先插一条：等控制服务推回来的那条，不然会出现两条
    private func send() {
        guard !inputDisabled, !composerDisabled, model.canSend, !sending, !receivingFiles, hasMessage else { return }
        // 引用回复：把被引用的那段话放在前面一起发，模型才知道在回哪句（卡片的回答不加）
        let text = reply.map { $0.card == nil ? Self.quoted($0.text) + draft : draft } ?? draft
        let files = attachments
        let id = msgId ?? UUID().uuidString
        let replyTo = reply?.outgoingId
        msgId = id
        sending = true
        error = nil
        scrollToBottomTrigger += 1
        Task {
            defer { sending = false }
            do {
                let sent = try await model.store.send(text: text, files: files, taskId: latestTask, replyTo: replyTo,
                                                      newConversation: isNew,
                                                      personaId: isNew ? effectivePersona?.id : nil,
                                                      copymePersona: copymePersonaId, clientMessageId: id)
                draft = ""
                attachments = []
                reply = nil
                msgId = nil
                onSentTask?(sent.taskId, sent.conversation)
                if isNew, let conversation = sent.conversation { onSent(conversation) }
                await model.refreshHome()
            } catch {
                self.error = model.errorText(error)
            }
        }
    }

    private func inlineTaskRow(task: TaskDetail) -> some View {
        HStack(alignment: .top, spacing: 11) {
            MEgentLogo(size: 28, cornerRadiusRatio: 0.25, state: taskAvatarState(for: task))
                .overlay {
                    RoundedRectangle(cornerRadius: 7, style: .continuous)
                        .strokeBorder(WorkspaceStyle.line, lineWidth: 0.5)
                        .allowsHitTesting(false)
                }
                .shadow(color: WorkspaceStyle.shadow, radius: 4, x: 0, y: 1)
                .padding(.top, 2)

            TaskProgressView(task: task, actions: taskActions)
            Spacer(minLength: 64)
        }
        .transition(.opacity.combined(with: .move(edge: .bottom)))
    }

    private func pendingStatusRow(state: MEgentMotionState) -> some View {
        HStack(alignment: .top, spacing: 11) {
            MEgentLogo(size: 28, cornerRadiusRatio: 0.25, state: state)
                .overlay {
                    RoundedRectangle(cornerRadius: 7, style: .continuous)
                        .strokeBorder(WorkspaceStyle.line, lineWidth: 0.5)
                        .allowsHitTesting(false)
                }
                .shadow(color: WorkspaceStyle.shadow, radius: 4, x: 0, y: 1)
                .padding(.top, 2)

            if copyme {
                GooThinkingBubble(label: model.t(state == .working ? "chat.working" : "chat.thinking"))
            } else {
                TaskPendingCard(label: model.t("chat.working"))
            }
            Spacer(minLength: 64)
        }
        .transition(.opacity.combined(with: .move(edge: .bottom)))
    }

    /// "> 原话"（太长只留前 200 字），后面空一行接新消息
    static func quoted(_ text: String) -> String {
        let trimmed = text.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else { return "" }
        let head = trimmed.count > 200 ? String(trimmed.prefix(200)) + "…" : trimmed
        return head.split(separator: "\n", omittingEmptySubsequences: false)
            .map { "> " + $0 }.joined(separator: "\n") + "\n\n"
    }

    // MARK: - Message Row

    struct Row: View {
        @Environment(AppModel.self) private var model
        let item: TimelineItem
        var avatarState: MEgentMotionState = .idle
        var arrival: Date? = nil
        var onReply: (() -> Void)? = nil
        var fileGroup: [TimelineItem]? = nil
        var attachedTask: TaskDetail? = nil
        var taskActions: TaskControlActions = TaskControlActions()
        @UIState private var opening = false
        @UIState private var openingId: Int?
        @UIState private var showAllFiles = false
        @UIState private var fileError: String?
        @UIState private var hovering = false
        @UIState private var copied = false

        static func copyText(_ item: TimelineItem) -> String? {
            guard item.outgoingFileId == nil else { return nil }
            let text = item.card?.prompt ?? item.text
            return text.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty ? nil : text
        }

        /// 控制服务发的是 "2026-11-26T10:00:00.123Z"；没有毫秒的老数据也认
        static func parseTime(_ raw: String) -> Date? {
            (try? Date(raw, strategy: Date.ISO8601FormatStyle(includingFractionalSeconds: true)))
                ?? (try? Date(raw, strategy: .iso8601))
        }

        static func copy(_ text: String) {
            NSPasteboard.general.clearContents()
            NSPasteboard.general.setString(text, forType: .string)
        }

        var body: some View {
            let ownMessage = item.who == "you"
            HStack(alignment: .top, spacing: 11) {
                if ownMessage { Spacer(minLength: 64) }

                if !ownMessage {
                    MEgentLogo(size: 28, cornerRadiusRatio: 0.25, state: avatarState)
                        .overlay {
                            RoundedRectangle(cornerRadius: 7, style: .continuous)
                                .strokeBorder(WorkspaceStyle.line, lineWidth: 0.5)
                                .allowsHitTesting(false)
                        }
                        .shadow(color: WorkspaceStyle.shadow, radius: 4, x: 0, y: 1)
                        .padding(.top, 2)
                }

                VStack(alignment: ownMessage ? .trailing : .leading, spacing: 6) {
                    if let attachedTask, !ownMessage {
                        TaskProgressView(task: attachedTask, actions: taskActions)
                    }
                    if let card = item.card {
                        CardView(card: card)
                            .frame(maxWidth: 580, alignment: .leading)
                    } else if let fileGroup, fileGroup.count > 1 {
                        fileGroupCard(fileGroup)
                    } else if let fileId = item.outgoingFileId, !item.files.isEmpty {
                        deliverableStack(fileId: fileId)
                    } else if let arrival, item.who == "it", item.files.isEmpty, !item.text.isEmpty {
                        StreamingReplyBubble(text: item.text, arrival: arrival)
                    } else {
                        bubbleView(ownMessage: ownMessage)
                    }

                    HStack(spacing: 6) {
                        if ownMessage { actions }
                        if let timestamp = Self.parseTime(item.createdAt) {
                            Text(timestamp.formatted(Date.FormatStyle(date: .abbreviated, time: .shortened)
                                .locale(Locale(identifier: model.lang))))
                                .font(.system(size: 11))
                                .foregroundStyle(.tertiary)
                        }
                        if !ownMessage { actions }
                    }
                    .padding(.horizontal, 4)
                }

                if !ownMessage { Spacer(minLength: 64) }
            }
            .contentShape(Rectangle())
            .onHover { hovering = $0 }
            .modifier(ReplySendEntrance(arrival: ownMessage ? arrival : nil))
        }

        /// 平时看不见，鼠标移到这条消息上才出现（读屏一直读得到）
        @ViewBuilder
        private var actions: some View {
            let text = Self.copyText(item)
            if text != nil || onReply != nil {
                HStack(spacing: 2) {
                    if let text {
                        MessageActionButton(symbol: copied ? "checkmark" : "doc.on.doc",
                                            label: model.t(copied ? "chat.copied" : "chat.copy")) {
                            Self.copy(text)
                            copied = true
                            Task {
                                try? await Task.sleep(for: .seconds(1.5))
                                copied = false
                            }
                        }
                    }
                    if let onReply {
                        MessageActionButton(symbol: "arrowshape.turn.up.left", label: model.t("chat.reply"),
                                            action: onReply)
                    }
                }
                .opacity(hovering || copied ? 1 : 0)
                .animation(.easeOut(duration: 0.12), value: hovering)
            }
        }

        /// 几个文件一张卡：默认列前 3 个，其余点"全部 N 个"展开
        private func fileGroupCard(_ group: [TimelineItem]) -> some View {
            let shown = showAllFiles ? group : Array(group.prefix(3))
            return VStack(alignment: .leading, spacing: 0) {
                HStack(spacing: 10) {
                    WorkspaceIcon(symbol: "doc.on.doc", size: 30)
                    Text(String(format: model.t("chat.file_group"), group.count))
                        .font(.system(size: 13.5, weight: .semibold))
                    Spacer(minLength: 0)
                }
                .padding(.bottom, 8)
                ForEach(shown, id: \.id) { file in
                    Divider().opacity(0.6)
                    HStack(spacing: 10) {
                        Image(systemName: "doc")
                            .font(.system(size: 12, weight: .medium))
                            .foregroundStyle(.secondary)
                            .frame(width: 16)
                        Text(file.files.first ?? "")
                            .font(.system(size: 13))
                            .lineLimit(1)
                            .truncationMode(.middle)
                        Spacer(minLength: 8)
                        if let id = file.outgoingFileId {
                            Button {
                                openInGroup(id)
                            } label: {
                                if openingId == id {
                                    ProgressView().controlSize(.mini)
                                } else {
                                    Text(model.t("chat.open_file"))
                                }
                            }
                            .buttonStyle(ToolbarPillButtonStyle())
                            .disabled(openingId != nil || !model.canSend)
                        }
                    }
                    .padding(.vertical, 6)
                }
                if group.count > 3 {
                    Divider().opacity(0.6)
                    Button {
                        withAnimation(.snappy(duration: 0.2)) { showAllFiles.toggle() }
                    } label: {
                        Text(showAllFiles ? model.t("chat.file_group_less")
                                          : String(format: model.t("chat.file_group_all"), group.count))
                            .font(.system(size: 12.5, weight: .medium))
                            .foregroundStyle(.secondary)
                            .frame(maxWidth: .infinity)
                            .padding(.top, 8)
                            .contentShape(Rectangle())
                    }
                    .buttonStyle(.plain)
                }
                if let fileError {
                    WorkspaceNotice(text: fileError).padding(.top, 6)
                }
            }
            .padding(12)
            .frame(maxWidth: 460)
            .background(WorkspaceStyle.surface, in: RoundedRectangle(cornerRadius: 14, style: .continuous))
            .overlay {
                RoundedRectangle(cornerRadius: 14, style: .continuous)
                    .strokeBorder(WorkspaceStyle.line, lineWidth: 0.75)
                    .allowsHitTesting(false)
            }
            .shadow(color: WorkspaceStyle.shadow, radius: 8, x: 0, y: 2)
        }

        private func openInGroup(_ id: Int) {
            openingId = id
            fileError = nil
            Task {
                defer { openingId = nil }
                do {
                    try await model.openFile(id)
                } catch {
                    fileError = model.errorText(error)
                }
            }
        }

        private func deliverableStack(fileId: Int) -> some View {
            VStack(alignment: .leading, spacing: 8) {
                ForEach(Array(item.files.enumerated()), id: \.offset) { _, file in
                    HStack(spacing: 12) {
                        WorkspaceIcon(symbol: "doc.richtext", size: 36)

                        VStack(alignment: .leading, spacing: 2) {
                            Text(file)
                                .font(.system(size: 13.5, weight: .semibold))
                                .lineLimit(2)
                            Text(model.t("chat.file_deliverable"))
                                .font(.system(size: 11.5))
                                .foregroundStyle(.secondary)
                        }

                        Spacer(minLength: 8)

                        Button {
                            open(fileId)
                        } label: {
                            HStack(spacing: 5) {
                                if opening {
                                    ProgressView().controlSize(.mini)
                                } else {
                                    Text(model.t("chat.open_file"))
                                    Image(systemName: "arrow.up.right")
                                        .font(.system(size: 10.5, weight: .bold))
                                }
                            }
                        }
                        .buttonStyle(PrimaryBrandButtonStyle(compact: true))
                        .disabled(opening || !model.canSend)
                    }
                    .padding(12)
                    .frame(maxWidth: 460)
                    .background(WorkspaceStyle.surface, in: RoundedRectangle(cornerRadius: 14, style: .continuous))
                    .overlay {
                        RoundedRectangle(cornerRadius: 14, style: .continuous)
                            .strokeBorder(WorkspaceStyle.line, lineWidth: 0.75)
                            .allowsHitTesting(false)
                    }
                    .shadow(color: WorkspaceStyle.shadow, radius: 8, x: 0, y: 2)
                }

                if let fileError {
                    WorkspaceNotice(text: fileError)
                        .frame(maxWidth: 460)
                }
            }
        }

        private func bubbleView(ownMessage: Bool) -> some View {
            VStack(alignment: .leading, spacing: 8) {
                if item.outgoingFileId == nil, !item.text.isEmpty {
                    ReplyMessageText(text: item.text, markdown: !ownMessage)
                }

                if !item.files.isEmpty {
                    VStack(alignment: .leading, spacing: 6) {
                        ForEach(Array(item.files.enumerated()), id: \.offset) { _, file in
                            HStack(spacing: 7) {
                                Image(systemName: "doc")
                                    .font(.system(size: 12, weight: .medium))
                                    .foregroundStyle(.primary)
                                Text(file)
                                    .font(.system(size: 12.5, weight: .medium))
                                    .lineLimit(2)
                            }
                            .padding(.horizontal, 9)
                            .padding(.vertical, 6)
                            .background(WorkspaceStyle.surface.opacity(0.75),
                                        in: RoundedRectangle(cornerRadius: 8, style: .continuous))
                            .overlay {
                                RoundedRectangle(cornerRadius: 8, style: .continuous)
                                    .strokeBorder(WorkspaceStyle.line, lineWidth: 0.5)
                                    .allowsHitTesting(false)
                            }
                        }
                    }
                }

                if let fileError {
                    Text(fileError)
                        .font(.system(size: 12))
                        .foregroundStyle(.secondary)
                }
            }
            .modifier(ReplyBubbleSurface(ownMessage: ownMessage))
        }

        private func open(_ id: Int) {
            opening = true
            fileError = nil
            Task {
                defer { opening = false }
                do {
                    try await model.openFile(id)
                } catch {
                    fileError = model.errorText(error)
                }
            }
        }
    }

    private struct JumpScrollKey: Equatable {
        let jump: EntryJump?
        let loaded: Bool
    }
}

/// 临时排查日志：log stream --predicate 'subsystem == "com.megent.client" && category == "chat"'
let chatLog = Logger(subsystem: "com.megent.client", category: "chat")

/// macOS 15+ 用 ScrollPosition(edge: .bottom) 贴底滚动，避免 ScrollViewProxy.scrollTo 在内容增高时误算偏移向上滚。
private struct ChatScrollContainer<Content: View>: View {
    @Binding var atEnd: Bool
    let scrollToBottomTrigger: Int
    let reduceMotion: Bool
    @ViewBuilder let content: (ScrollViewProxy) -> Content

    var body: some View {
        if #available(macOS 15.0, *) {
            ModernChatScrollView(
                atEnd: $atEnd,
                scrollToBottomTrigger: scrollToBottomTrigger,
                reduceMotion: reduceMotion,
                content: content
            )
        } else {
            ScrollViewReader { proxy in
                ScrollView {
                    content(proxy)
                }
                .defaultScrollAnchor(.bottom)
                .onChange(of: scrollToBottomTrigger) { _, _ in
                    atEnd = true
                    if reduceMotion {
                        proxy.scrollTo("conversation-end", anchor: .bottom)
                    } else {
                        withAnimation(.easeOut(duration: 0.18)) {
                            proxy.scrollTo("conversation-end", anchor: .bottom)
                        }
                    }
                }
            }
        }
    }
}

private struct ScrollMetrics: Equatable {
    let offsetY: CGFloat
    let contentHeight: CGFloat
    let containerHeight: CGFloat
}

@available(macOS 15.0, *)
private struct ModernChatScrollView<Content: View>: View {
    @Binding var atEnd: Bool
    let scrollToBottomTrigger: Int
    let reduceMotion: Bool
    @ViewBuilder let content: (ScrollViewProxy) -> Content

    @UIState private var position = ScrollPosition(edge: .bottom)

    var body: some View {
        ScrollViewReader { proxy in
            ScrollView {
                content(proxy)
            }
            .defaultScrollAnchor(.bottom)
            .scrollPosition($position)
            .onScrollGeometryChange(for: ScrollMetrics.self) { geo in
                ScrollMetrics(
                    offsetY: geo.contentOffset.y,
                    contentHeight: geo.contentSize.height,
                    containerHeight: geo.containerSize.height
                )
            } action: { old, new in
                let nearBottom = new.contentHeight <= new.containerHeight
                    || (new.offsetY + new.containerHeight >= new.contentHeight - 64)
                if nearBottom {
                    if !atEnd { atEnd = true }
                } else {
                    let contentGrew = new.contentHeight > old.contentHeight + 1
                    let userScrolledUp = new.offsetY < old.offsetY - 2
                    if atEnd && contentGrew && !userScrolledUp {
                        position.scrollTo(edge: .bottom)
                    } else if atEnd {
                        atEnd = false
                    }
                }
            }
            .onChange(of: scrollToBottomTrigger) { _, _ in
                atEnd = true
                if reduceMotion {
                    position.scrollTo(edge: .bottom)
                } else {
                    withAnimation(.easeOut(duration: 0.18)) {
                        position.scrollTo(edge: .bottom)
                    }
                }
            }
        }
    }
}

/// macOS 14 没有滚动位置回调，只能继续用底部标记；值没变就不写，少一次重画
private struct LegacyEndSentinel: ViewModifier {
    @Binding var atEnd: Bool
    func body(content: Content) -> some View {
        if #available(macOS 15.0, *) {
            content
        } else {
            content
                .onAppear { if !atEnd { atEnd = true } }
                .onDisappear { if atEnd { atEnd = false } }
        }
    }
}

/// 消息下面的小图标按钮（复制、引用回复）
private struct MessageActionButton: View {
    let symbol: String
    let label: String
    let action: () -> Void
    @UIState private var over = false

    var body: some View {
        Button(action: action) {
            Image(systemName: symbol)
                .font(.system(size: 11, weight: .medium))
                .foregroundStyle(over ? Color.primary : Color.secondary)
                .frame(width: 22, height: 20)
                .background(over ? Color.primary.opacity(0.08) : .clear,
                            in: RoundedRectangle(cornerRadius: 5, style: .continuous))
                .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .onHover { over = $0 }
        .help(label)
        .accessibilityLabel(label)
    }
}

/// 发送框面板里的分段按钮（思考档、记忆档）：选中的一格白底，做不到的一格灰掉不能点。
struct SegmentPicker: View {
    struct Option: Identifiable {
        let id: String
        let title: String
        let enabled: Bool
    }

    let options: [Option]
    let selection: String
    let onSelect: (String) -> Void

    var body: some View {
        HStack(spacing: 2) {
            ForEach(options) { option in
                let on = option.id == selection
                Button {
                    if option.enabled && !on { onSelect(option.id) }
                } label: {
                    Text(option.title)
                        .font(.system(size: 12, weight: on ? .semibold : .regular))
                        .foregroundStyle(on ? Color.primary : (option.enabled ? Color.secondary : Color.secondary.opacity(0.45)))
                        .padding(.horizontal, 12)
                        .padding(.vertical, 5)
                        .background {
                            if on {
                                Capsule().fill(.clear).liquidGlassCapsule(selected: true)
                            }
                        }
                        .contentShape(Capsule())
                }
                .buttonStyle(.plain)
                .disabled(!option.enabled)
            }
        }
        .padding(2)
        .background(Color.primary.opacity(0.06), in: Capsule())
        .overlay { Capsule().strokeBorder(.white.opacity(0.45), lineWidth: 0.75).allowsHitTesting(false) }
    }
}

// MARK: - 液态玻璃（macOS 26 起用系统的 Liquid Glass；更老的系统退回超薄毛玻璃 + 白色高光边）

extension View {
    @ViewBuilder
    func liquidGlass(cornerRadius: CGFloat) -> some View {
        let shape = RoundedRectangle(cornerRadius: cornerRadius, style: .continuous)
        if #available(macOS 26.0, *) {
            self.glassEffect(.regular, in: shape)
        } else {
            self.background(.ultraThinMaterial, in: shape)
                .overlay { shape.strokeBorder(.white.opacity(0.6), lineWidth: 1).allowsHitTesting(false) }
        }
    }

    @ViewBuilder
    func liquidGlassCapsule(selected: Bool = false) -> some View {
        if #available(macOS 26.0, *) {
            self.glassEffect(selected ? .regular.tint(.white.opacity(0.55)) : .regular.interactive(), in: Capsule())
        } else {
            self.background(selected ? AnyShapeStyle(.white.opacity(0.9)) : AnyShapeStyle(.thinMaterial), in: Capsule())
                .overlay { Capsule().strokeBorder(.white.opacity(0.7), lineWidth: 0.75).allowsHitTesting(false) }
        }
    }
}
