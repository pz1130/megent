import MEgentCore
import SwiftUI

enum WorkspaceDestination: Hashable {
    case conversation(String)
    case newConversation
    case copyMe, notes, ledger, schedules, settings
}

struct RootView: View {
    @Environment(AppModel.self) private var model
    @Environment(\.accessibilityReduceMotion) private var reduceMotion
    @UIState private var destination: WorkspaceDestination = .conversation("general")
    @UIState private var choseDestination = false
    @UIState private var settingsCategory: SettingsView.Category = .models
    @UIState private var importPersona: String?
    @UIState private var runningAction: String?
    @UIState private var stopping = false
    @UIState private var confirmStopAll = false
    @UIState private var stopFeedback: String?
    @UIState private var stopFeedbackTask: Task<Void, Never>?
    @UIState private var actionError: String?

    var body: some View {
        let glass = WorkspaceThemeStore.shared.glass
        HStack(spacing: glass ? 10 : 0) {
            Sidebar(destination: destination, onSelect: select, onStop: { confirmStopAll = true },
                    runningAction: runningAction, stopping: stopping, justStopped: stopFeedback != nil)
                .modifier(GlassPanel(on: glass, clip: false))      // 不裁：收起时的提示要伸到侧栏外面
                .zIndex(1)
            if !glass {
                Rectangle().fill(WorkspaceStyle.line).frame(width: 0.75)
            }
            VStack(spacing: 0) {
                header
                connectionNotice
                workspace
                    .id(destination)
                    .frame(maxWidth: .infinity, maxHeight: .infinity)
            }
            .background(WorkspaceStyle.canvas)
            .modifier(GlassPanel(on: glass))
        }
        .padding(glass ? 10 : 0)
        .background {
            if glass { WorkspaceBackdrop().ignoresSafeArea() }
        }
        .background(TrafficLightInset(inset: glass ? 10 : 0).frame(width: 0, height: 0))
        .ignoresSafeArea(.container, edges: .top)
        .frame(minWidth: 960, minHeight: 620)
        .alert(model.t("settings.stop_all_confirm"), isPresented: $confirmStopAll) {
            Button(model.t("settings.stop_all"), role: .destructive) { stop() }
            Button(model.t("common.cancel"), role: .cancel) {}
        } message: {
            Text(model.t("settings.stop_all_confirm_detail"))
        }
        .tint(WorkspaceStyle.tint)
        .onChange(of: model.syncRevision, initial: true) {
            guard model.syncRevision > 0, !choseDestination else { return }
            if let waiting = model.conversations.first(where: { $0.kind != "general" && $0.waiting != nil }) {
                destination = .conversation(waiting.id)
            }
            choseDestination = true
        }
        .onChange(of: model.pendingEntryJump) { _, jump in
            guard let jump else { return }
            select(.conversation(jump.conversation))
        }
        .task(id: importPollKey) {
            // 导入在后台干活时每 3 秒刷新一次进度；等你确认来源、点卡片时不刷（可能一等好几天）——
            // 那时候的变化都是你在客户端里点出来的，点完会自己刷新
            guard model.importStatus?.isActive == true else { return }
            while !Task.isCancelled && model.importStatus?.isActive == true {
                do { try await Task.sleep(for: .seconds(3)) } catch { return }
                if model.connected { await model.refreshHome() }
            }
        }
    }

    private var importPollKey: String {
        guard let status = model.importStatus else { return "" }
        return "\(status.runId)|\(status.isActive)"
    }

    private var title: String {
        switch destination {
        case .conversation("general"): model.t("conv.general")
        case .conversation(let id): model.conversations.first(where: { $0.id == id })?.title ?? model.t("home.chat")
        case .newConversation: model.t("conv.new")
        case .copyMe: model.t("copyme.page.title")
        case .notes: model.t("notes.page.title")
        case .ledger: model.t("ledger.page.title")
        case .schedules: model.t("schedules.page.title")
        case .settings: model.t("home.settings")
        }
    }

    private var header: some View {
        ZStack {
            WindowDragArea()
            HStack(spacing: 10) {
                Text(title)
                    .font(.system(size: 15.5, weight: .semibold))
                    .lineLimit(1)
                    .accessibilityAddTraits(.isHeader)
                if destination == .conversation("general") && !model.quarantined {
                    if let status = model.importStatus {
                        Button { openImportSettings() } label: {
                            StatusPill(text: status.text, icon: "tray.and.arrow.down")
                        }
                        .buttonStyle(.plain)
                    }
                }
                Spacer(minLength: 0)
                if stopping {
                    HStack(spacing: 6) {
                        ProgressView().controlSize(.mini)
                        Text(model.t("settings.stopping"))
                            .font(.system(size: 11.5, weight: .semibold))
                            .lineLimit(1)
                    }
                    .foregroundStyle(.secondary)
                    .padding(.horizontal, 10)
                    .padding(.vertical, 5)
                    .background(WorkspaceStyle.surfaceElevated, in: Capsule())
                    .overlay(Capsule().strokeBorder(WorkspaceStyle.line, lineWidth: 0.75))
                    .transition(.opacity)
                } else if let stopFeedback {
                    StatusPill(text: stopFeedback, icon: "checkmark.circle.fill", inverted: true)
                        .transition(.opacity)
                }
            }
            .padding(.leading, 24)
            .padding(.trailing, 20)
            .animation(reduceMotion ? nil : .easeInOut(duration: 0.18), value: stopping)
            .animation(reduceMotion ? nil : .easeInOut(duration: 0.18), value: stopFeedback)
        }
        .frame(height: 54)
        .background(WorkspaceStyle.surface)
        .overlay(alignment: .bottom) {
            Rectangle().fill(WorkspaceStyle.line).frame(height: 0.75)
        }
    }

    @ViewBuilder
    private var workspace: some View {
        switch destination {
        case .conversation("general"):
            HomeView(runningAction: runningAction, onRunAction: run, onOpenImport: { openImportSettings() },
                     onOpenTask: openTask, onOpenModelSettings: { select(.settings) })
        case .conversation(let id):
            ConversationView(conversationId: id)
        case .newConversation:
            ChatView(conversation: nil, isNew: true, onSent: { id in
                if destination == .newConversation { select(.conversation(id)) }
            })
        case .copyMe:
            CopyMeView(onOpenImport: { openImportSettings(persona: $0) })
        case .notes:
            NotesView()
        case .ledger:
            LedgerView()
        case .schedules:
            SchedulesView()
        case .settings:
            SettingsView(initialCategory: settingsCategory, importPersona: importPersona)
                .id("\(settingsCategory.rawValue):\(importPersona ?? "")")
        }
    }

    @ViewBuilder
    private var connectionNotice: some View {
        let notice = !model.connected || model.snapshotFailed ? "conn.disconnected"
            : (model.versionMismatch ? "conn.version_mismatch" : nil)
        if notice != nil || actionError != nil {
            VStack(spacing: 8) {
                if let notice { WorkspaceNotice(text: model.t(notice)) }
                if let actionError { WorkspaceNotice(text: actionError) }
            }
            .padding(.horizontal, 20)
            .padding(.top, 12)
        }
    }

    private func select(_ target: WorkspaceDestination) {
        choseDestination = true
        if target == .settings {
            settingsCategory = .models
            importPersona = nil
        }
        destination = target
    }

    /// 主聊天的"去导入"链接、标题栏的导入进度、复制我页的"导入资料"：打开设置并定位到"导入资料"
    private func openImportSettings(persona: String? = nil) {
        choseDestination = true
        importPersona = persona
        settingsCategory = .imports
        destination = .settings
    }

    private func openTask(_ taskId: String) {
        Task {
            guard let id = await model.conversation(for: taskId) else { return }
            select(.conversation(id))
        }
    }

    private func run(_ method: String) {
        guard runningAction == nil else { return }
        runningAction = method
        actionError = nil
        Task {
            defer { runningAction = nil }
            do {
                _ = try await model.call(method)
                await model.refreshHome()
            } catch {
                actionError = model.errorText(error)
            }
        }
    }

    private func stop() {
        guard !stopping else { return }
        stopFeedbackTask?.cancel()
        stopFeedbackTask = nil
        stopFeedback = nil
        stopping = true
        actionError = nil
        Task {
            defer { stopping = false }
            do {
                _ = try await model.call("stop.all")
                await model.refreshHome()
                stopFeedback = model.t("settings.stopped_all")
                stopFeedbackTask = Task {
                    do { try await Task.sleep(for: .seconds(2.5)) } catch { return }
                    stopFeedback = nil
                }
            } catch {
                actionError = model.errorText(error)
            }
        }
    }
}
