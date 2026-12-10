import AppKit
import MEgentCore
import SwiftUI

struct HomeView: View {
    @Environment(AppModel.self) private var model
    let runningAction: String?
    let onRunAction: (String) -> Void
    let onOpenImport: () -> Void
    let onOpenTask: (String) -> Void
    var onOpenModelSettings: () -> Void = {}
    @UIState private var computerBusy = false
    @UIState private var computerNotice: String?
    @UIState private var dismissingImportPrompt = false
    @UIState private var importPromptError: String?
    @UIState private var overviewShown = false
    @UIState private var overviewCollapse: Task<Void, Never>?
    @UIState private var overviewHeight: CGFloat = 34
    @UIState private var overviewStrip: CGRect = .zero
    @UIState private var taskDetails: TaskDetail?
    @UIState private var sentTaskId: String?
    @UIState private var taskActionInFlight = false
    @UIState private var taskActionError: String?
    @UIState private var skillDraft: String?

    private var generalTaskIds: Set<String> {
        Set(model.conversations.first { $0.id == "general" }?.taskIds ?? [])
    }

    private var trackedTaskId: String? {
        let ids = generalTaskIds
        if let sentTaskId, !ids.contains(sentTaskId) {
            return sentTaskId
        }
        if let match = model.homeV3?.tasks.first(where: { ids.contains($0.taskId) }) {
            return match.taskId
        }
        return sentTaskId ?? model.conversations.first { $0.id == "general" }?.taskIds.last
    }

    private var activeTaskDetail: TaskDetail? {
        guard let id = trackedTaskId, let taskDetails, taskDetails.taskId == id else { return nil }
        return taskDetails
    }

    private var liveTaskID: String? {
        guard model.canSend, let details = activeTaskDetail,
              ["queued", "running", "verifying"].contains(details.state) else { return nil }
        return details.taskId
    }

    private var isGeneralTaskWorking: Bool {
        if let details = activeTaskDetail {
            return ["queued", "running", "verifying"].contains(details.state)
        }
        return sentTaskId != nil
    }

    var body: some View {
        VStack(spacing: 0) {
            if !model.quarantined {
                attentionCard
            }
            if model.connected && !model.versionMismatch && !model.snapshotFailed {
                overviewReveal
                if model.importPrompt && !model.quarantined {
                    importPrompt
                }
            }
            ChatView(
                conversation: "general",
                working: isGeneralTaskWorking,
                runningAction: runningAction,
                onOpenTask: onOpenTask,
                onSentTask: { taskId, conv in
                    guard let taskId, conv == nil || conv == "general" else { return }
                    sentTaskId = taskId
                    Task { await loadTaskDetail(taskId) }
                },
                taskDetail: activeTaskDetail,
                taskActions: activeTaskDetail.map(taskControlActions) ?? TaskControlActions()
            )
        }
        .frame(maxWidth: .infinity, maxHeight: .infinity)
        .sheet(isPresented: Binding(get: { skillDraft != nil }, set: { if !$0 { skillDraft = nil } })) {
            if let id = skillDraft { SkillPreviewView(id: id) }
        }
        .task(id: "\(model.activityRevision)|\(trackedTaskId ?? "")") {
            await refreshTaskDetail()
        }
        .task(id: liveTaskID) {
            guard let id = liveTaskID else { return }
            while !Task.isCancelled {
                try? await Task.sleep(for: .seconds(0.75))
                guard !Task.isCancelled, liveTaskID == id else { return }
                let revision = model.activityRevision
                let current = await model.store.taskDetail(id)
                if !Task.isCancelled, liveTaskID == id, revision == model.activityRevision, let current {
                    taskDetails = current
                }
            }
        }
    }

    private func refreshTaskDetail() async {
        guard model.canSend, let id = trackedTaskId else {
            taskDetails = nil
            return
        }
        await loadTaskDetail(id)
    }

    private func loadTaskDetail(_ id: String) async {
        guard model.canSend else { return }
        let current = await model.store.taskDetail(id)
        if !Task.isCancelled, trackedTaskId == id || sentTaskId == id {
            taskDetails = current
            if let current, ["done", "failed", "cancelled"].contains(current.state), sentTaskId == id {
                sentTaskId = nil
            }
        }
    }

    private func taskControlActions(_ task: TaskDetail) -> TaskControlActions {
        TaskControlActions(
            actionInFlight: taskActionInFlight,
            actionError: taskActionError,
            onResume: { runTaskAction { await model.store.resumeTask(task.taskId) } },
            onStop: { runTaskAction { await model.store.stopTask(task.taskId) } },
            onUndo: {
                runTaskAction {
                    let result = await model.store.undoTask(task.taskId)
                    if !result.ok, let reason = result.reasonKey {
                        let detail = model.t(reason)
                        if detail != reason { taskActionError = detail }
                    }
                    return result.ok
                }
            },
            onSummarizeSkill: {
                skillDraft = try await model.store.exportStart(taskId: task.taskId)
            }
        )
    }

    private func runTaskAction(_ work: @escaping () async -> Bool) {
        guard !taskActionInFlight, model.canSend else { return }
        taskActionInFlight = true
        taskActionError = nil
        Task {
            defer { taskActionInFlight = false }
            if !(await work()), taskActionError == nil { taskActionError = model.t("action.failed") }
            await model.refreshHome()
        }
    }

    /// 首页顶部的提醒卡：出了什么问题（在上）和要你处理的事（在下）放在同一张卡里，一件事说一次。
    /// 都没有就不显示。
    private var problems: [HealthProblem] {
        guard let health = model.health, !health.ok else { return [] }
        return health.items
    }

    @ViewBuilder
    private var attentionCard: some View {
        let problems = problems
        let items = model.needsYou
        if !problems.isEmpty || !items.isEmpty {
            ScrollView {
                VStack(alignment: .leading, spacing: 0) {
                    ForEach(Array(problems.enumerated()), id: \.offset) { index, problem in
                        if index > 0 { attentionDivider }
                        problemRow(problem)
                    }
                    if !problems.isEmpty && !items.isEmpty { attentionDivider }
                    ForEach(Array(items.enumerated()), id: \.element.id) { index, item in
                        if index > 0 { attentionDivider }
                        needsYouRow(item)
                    }
                }
            }
            .scrollBounceBehavior(.basedOnSize)
            .frame(maxHeight: 260)
            .fixedSize(horizontal: false, vertical: problems.count + items.count < 3)
            .background(WorkspaceStyle.surface, in: RoundedRectangle(cornerRadius: 14, style: .continuous))
            .overlay {
                RoundedRectangle(cornerRadius: 14, style: .continuous)
                    .strokeBorder(WorkspaceStyle.line, lineWidth: 0.75)
                    .allowsHitTesting(false)
            }
            .clipShape(RoundedRectangle(cornerRadius: 14, style: .continuous))
            .shadow(color: WorkspaceStyle.shadow, radius: 10, x: 0, y: 2)
            .frame(maxWidth: 780)
            .padding(.horizontal, 24)
            .padding(.top, 12)
            .padding(.bottom, 6)
            .frame(maxWidth: .infinity)
        }
    }

    private var attentionDivider: some View {
        Rectangle().fill(WorkspaceStyle.line).frame(height: 0.75).padding(.leading, 42)
    }

    private func problemRow(_ problem: HealthProblem) -> some View {
        let parts = problem.headline
        return HStack(alignment: .center, spacing: 10) {
            Image(systemName: "exclamationmark.triangle.fill")
                .font(.system(size: 13, weight: .semibold))
                .foregroundStyle(Color.orange)
                .frame(width: 20)
            VStack(alignment: .leading, spacing: 3) {
                Text(parts.title)
                    .font(.system(size: 13, weight: .semibold))
                if !parts.detail.isEmpty {
                    Text(parts.detail)
                        .font(.system(size: 12))
                        .foregroundStyle(.secondary)
                }
            }
            .fixedSize(horizontal: false, vertical: true)
            .frame(maxWidth: .infinity, alignment: .leading)
            .textSelection(.enabled)
            if problem.opensModelSettings {
                Button(model.t("home.go_settings"), action: onOpenModelSettings)
                    .buttonStyle(ToolbarPillButtonStyle())
            }
        }
        .padding(.horizontal, 14)
        .padding(.vertical, 12)
    }

    @ViewBuilder
    private func needsYouRow(_ item: NeedsYouItem) -> some View {
        if let card = item.card {
            CardView(card: card, highlighted: true, embedded: true)
        } else if let task = item.taskId {
            HStack(alignment: .center, spacing: 10) {
                Image(systemName: "pause.circle")
                    .font(.system(size: 14, weight: .medium))
                    .foregroundStyle(.secondary)
                    .frame(width: 20)
                Text(item.waiting)
                    .font(.system(size: 13))
                    .lineLimit(2)
                    .frame(maxWidth: .infinity, alignment: .leading)
                Button(model.t("home.open_task")) { onOpenTask(task) }
                    .buttonStyle(ToolbarPillButtonStyle())
            }
            .padding(.horizontal, 14)
            .padding(.vertical, 11)
        }
    }

    /// 电脑操作正在进行时一直摊开；平时收成一条细边，鼠标移上去才展开，移开稍等一下再收起。
    /// 出了问题不在这里摊开：问题写在上面的提醒卡里
    private var overviewPinned: Bool {
        if let cs = model.computerStatus, cs.state != "free" { return true }
        return false
    }

    private var overviewReveal: some View {
        Group {
            if overviewPinned {
                overview
            } else {
                overviewDrawer
            }
        }
    }

    /// 平时只有一根细横条占位；鼠标移到顶部这一带，概况从顶边往下滑出来、浮在聊天上面（聊天不跟着跳），
    /// 鼠标一直在这一带就一直开着，离开稍等一下再滑回去。
    /// 开不开只看鼠标的真实位置（定时看一眼），不靠悬停事件——横条、浮层、聊天各自的悬停进出先后一乱就会自己收起，
    /// 鼠标在聊天内容上时外层也收不到悬停。
    private var overviewDrawer: some View {
        Capsule()
            .fill(WorkspaceStyle.lineStrong)
            .frame(width: 36, height: 3)
            .opacity(overviewShown ? 0 : 1)
            .frame(maxWidth: .infinity, minHeight: 10)
            .onGeometryChange(for: CGRect.self, of: { $0.frame(in: .global) }) { overviewStrip = $0 }
            .task {
                // 鼠标一动就看一眼它在哪（整个程序的鼠标移动都经过这里，鼠标在聊天内容上也收得到）；
                // 不动就不看——以前每 0.08 秒查一次，程序放在后台也一直在查
                for window in NSApp.windows where window.styleMask.contains(.titled) {
                    window.acceptsMouseMovedEvents = true
                }
                let monitor = NSEvent.addLocalMonitorForEvents(
                    matching: [.mouseMoved, .leftMouseDragged, .rightMouseDragged, .otherMouseDragged]
                ) { event in
                    MainActor.assumeIsolated { overviewPointer(inside: pointerInOverviewBand()) }
                    return event
                }
                defer { if let monitor { NSEvent.removeMonitor(monitor) } }
                while !Task.isCancelled {
                    try? await Task.sleep(for: .seconds(3600))
                }
            }
            .task(id: overviewShown) {
                // 展开着的时候还是每 0.08 秒看一眼：鼠标移出窗口、切到别的程序时没有移动事件送过来，要靠这个收起
                guard overviewShown else { return }
                while !Task.isCancelled {
                    try? await Task.sleep(for: .milliseconds(80))
                    overviewPointer(inside: pointerInOverviewBand())
                }
            }
            .accessibilityElement()
            .accessibilityLabel(model.t("home.overview_show"))
            .accessibilityAddTraits(.isButton)
            .accessibilityAction { setOverviewShown(!overviewShown) }
            .overlay(alignment: .top) {
                overview
                    .background(.regularMaterial)
                    .shadow(color: WorkspaceStyle.shadow, radius: overviewShown ? 10 : 0, x: 0, y: 4)
                    .onGeometryChange(for: CGFloat.self, of: { $0.size.height }) { overviewHeight = $0 }
                    .offset(y: overviewShown ? 0 : -(overviewHeight + 16))
                    .allowsHitTesting(overviewShown)
                    // 只在横条顶边往下的区域里可见：收起时藏在顶边上面，展开就像从顶边拉下来
                    .frame(height: overviewHeight + 16, alignment: .top)
                    .clipped()
                    .allowsHitTesting(overviewShown)
            }
            .zIndex(1)
    }

    /// 收起时：横条往下这么高都算"到了这一带"（比细横条宽松，好碰到）
    private static let overviewTriggerBand: CGFloat = 26

    /// 鼠标现在是不是在顶部这一带：从窗口顶边（含"主聊天"标题栏）往下，收起时到横条下 26pt，展开时到整条概况底部；
    /// 左右只算主区域（侧栏不算）
    private func pointerInOverviewBand() -> Bool {
        guard overviewStrip.width > 0, NSApp.isActive,
              let window = NSApp.mainWindow, let content = window.contentView else { return false }
        let screenPoint = NSEvent.mouseLocation
        guard window.frame.contains(screenPoint) else { return false }
        let local = content.convert(window.convertPoint(fromScreen: screenPoint), from: nil)
        let x = local.x
        let y = content.isFlipped ? local.y : content.bounds.height - local.y
        let reach = overviewShown ? overviewHeight + 6 : Self.overviewTriggerBand
        return x >= overviewStrip.minX && x <= overviewStrip.maxX
            && y >= 0 && y <= overviewStrip.minY + reach
    }

    private func overviewPointer(inside: Bool) {
        guard !overviewPinned else { return }
        if inside {
            overviewCollapse?.cancel()
            overviewCollapse = nil
            setOverviewShown(true)
        } else if overviewShown && overviewCollapse == nil {
            overviewCollapse = Task {
                try? await Task.sleep(for: .milliseconds(450))
                guard !Task.isCancelled else { return }
                overviewCollapse = nil
                setOverviewShown(false)
            }
        }
    }

    private func setOverviewShown(_ shown: Bool) {
        guard overviewShown != shown else { return }
        withAnimation(.spring(response: 0.28, dampingFraction: 0.9)) { overviewShown = shown }
    }

    /// 首页顶部的概况：平时只占一行（✓ 一切正常 · 本月已用… · 我的档案），有问题时才在下面列出来
    private var overview: some View {
        VStack(alignment: .leading, spacing: 6) {
            HStack(spacing: 10) {
                if let health = model.health, health.ok {
                    Label(model.t("home.health_ok"), systemImage: "checkmark.circle")
                        .foregroundStyle(.secondary)
                }
                if !budgetText.isEmpty {
                    if model.health?.ok == true {
                        Text("·").foregroundStyle(.tertiary)
                    }
                    Label(budgetText, systemImage: "creditcard")
                        .foregroundStyle(.secondary)
                }
                Spacer(minLength: 8)
                OverviewLinkButton(title: model.t("home.my_profile"), icon: "person.text.rectangle") {
                    onRunAction("profile.export")
                }
                .disabled(!model.canSend || runningAction != nil)
            }
            .font(.system(size: 12))
            .labelStyle(OverviewLabelStyle())
            .lineLimit(1)

            if let cs = model.computerStatus, cs.state != "free" {
                computerBanner(cs)
            }
        }
        .frame(maxWidth: 780, alignment: .leading)
        .padding(.horizontal, 24)
        .padding(.vertical, 7)
        .frame(maxWidth: .infinity)
        .background(WorkspaceStyle.surface)
        .overlay(alignment: .bottom) { Rectangle().fill(WorkspaceStyle.line).frame(height: 0.75) }
    }

    private var importPrompt: some View {
        HStack(alignment: .top, spacing: 12) {
            Image(systemName: "tray.and.arrow.down")
                .font(.system(size: 15, weight: .semibold))
                .foregroundStyle(WorkspaceStyle.tint)
                .padding(.top, 1)
                .accessibilityHidden(true)
            VStack(alignment: .leading, spacing: 5) {
                Text(model.t("home.import_prompt.title"))
                    .font(.system(size: 13.5, weight: .semibold))
                Text(model.t("home.import_prompt.body"))
                    .font(.system(size: 12.5))
                    .foregroundStyle(.secondary)
                    .fixedSize(horizontal: false, vertical: true)
                Button(model.t("home.import_prompt.go"), action: onOpenImport)
                    .buttonStyle(.link)
                    .font(.system(size: 12.5, weight: .medium))
                if let importPromptError {
                    Text(importPromptError)
                        .font(.system(size: 12))
                        .foregroundStyle(.red)
                }
            }
            Spacer(minLength: 8)
            Button(model.t("home.import_prompt.dismiss")) { dismissImportPrompt() }
                .buttonStyle(ToolbarPillButtonStyle())
                .disabled(dismissingImportPrompt || !model.canSend)
        }
        .padding(.horizontal, 14)
        .padding(.vertical, 12)
        .background(WorkspaceStyle.surfaceMuted, in: RoundedRectangle(cornerRadius: 12, style: .continuous))
        .overlay {
            RoundedRectangle(cornerRadius: 12, style: .continuous)
                .strokeBorder(WorkspaceStyle.line, lineWidth: 0.75)
                .allowsHitTesting(false)
        }
        .frame(maxWidth: 780)
        .padding(.horizontal, 24)
        .padding(.top, 12)
        .frame(maxWidth: .infinity)
    }

    private func dismissImportPrompt() {
        guard !dismissingImportPrompt else { return }
        dismissingImportPrompt = true
        Task {
            defer { dismissingImportPrompt = false }
            importPromptError = nil
            do {
                _ = try await model.call("settings.set", ["key": .string("import.prompt_dismissed"), "value": .bool(true)])
            } catch {
                importPromptError = model.errorText(error)
            }
            await model.refreshHome()
        }
    }

    private var budgetText: String {
        guard let budget = model.homeV3?.budget else { return "" }
        let text = String(format: model.t("home.budget_spent"), budget.spent)
        return budget.estimated ? text + model.t("home.budget_estimated") : text
    }

    @ViewBuilder
    private func computerBanner(_ cs: ComputerStatus) -> some View {
        let title = cs.taskTitle ?? cs.taskId ?? ""
        VStack(alignment: .leading, spacing: 4) {
            HStack(spacing: 10) {
                if cs.state == "held" {
                    Label(String(format: model.t("home.computer.using"), title), systemImage: "desktopcomputer")
                        .font(.footnote.weight(.medium))
                    Spacer()
                    Button(model.t("home.computer.takeover")) {
                        runTakeover(cs.taskId)
                    }
                    .buttonStyle(ToolbarPillButtonStyle())
                    .disabled(computerBusy || !model.canSend)
                } else if cs.state == "takeover" {
                    Label(String(format: model.t("home.computer.taking_over"), title), systemImage: "hand.raised")
                        .font(.footnote.weight(.medium))
                    Spacer()
                    Button(model.t("home.computer.handback")) {
                        runHandback(cs.taskId)
                    }
                    .buttonStyle(PrimaryBrandButtonStyle(compact: true))
                    .disabled(computerBusy || !model.canSend)
                } else if cs.state == "handing_back" {
                    Label(model.t("home.computer.handing_back"), systemImage: "hourglass")
                        .font(.footnote.weight(.medium))
                        .foregroundStyle(.secondary)
                }
            }
            if let notice = computerNotice {
                Text(notice)
                    .font(.caption)
                    .foregroundStyle(.secondary)
            }
        }
        .padding(.horizontal, 10)
        .padding(.vertical, 8)
        .background(WorkspaceStyle.surfaceMuted.opacity(0.65), in: RoundedRectangle(cornerRadius: 10))
    }

    private func runTakeover(_ taskId: String?) {
        computerBusy = true
        computerNotice = nil
        Task {
            _ = await model.store.takeover(taskId: taskId)
            await model.refreshHome()
            computerBusy = false
        }
    }

    private func runHandback(_ taskId: String?) {
        computerBusy = true
        computerNotice = nil
        Task {
            let key = await model.store.handback(taskId: taskId)
            if key == "computer.handback_still_active" {
                computerNotice = model.t("home.computer.still_active")
            }
            await model.refreshHome()
            computerBusy = false
        }
    }
}

/// 概况行里图标和字靠得近一点
private struct OverviewLabelStyle: LabelStyle {
    func makeBody(configuration: Configuration) -> some View {
        HStack(spacing: 5) {
            configuration.icon.font(.system(size: 11.5))
            configuration.title
        }
    }
}

/// 概况行右边的小按钮：平时只是灰字，鼠标移上去才有底色
private struct OverviewLinkButton: View {
    @Environment(\.isEnabled) private var enabled
    let title: String
    let icon: String
    let action: () -> Void
    @UIState private var hovered = false

    var body: some View {
        Button(action: action) {
            Label(title, systemImage: icon)
                .font(.system(size: 12, weight: .medium))
                .labelStyle(OverviewLabelStyle())
                .foregroundStyle(hovered && enabled ? AnyShapeStyle(.primary) : AnyShapeStyle(.secondary))
                .padding(.horizontal, 8)
                .padding(.vertical, 3)
                .background(hovered && enabled ? WorkspaceStyle.surfaceMuted : .clear, in: Capsule())
                .contentShape(Capsule())
        }
        .buttonStyle(.plain)
        .opacity(enabled ? 1 : 0.45)
        .onHover { hovered = $0 }
        .animation(.easeOut(duration: 0.12), value: hovered)
    }
}
