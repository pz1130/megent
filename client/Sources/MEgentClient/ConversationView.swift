import MEgentCore
import SwiftUI

struct ConversationView: View {
    @Environment(AppModel.self) private var model
    let conversationId: String
    @UIState private var details: TaskDetail?
    @UIState private var schedule: ScheduleRow?
    @UIState private var actionInFlight = false
    @UIState private var skillDraft: String?
    @UIState private var actionError: String?

    private var row: ConvRow? { model.conversations.first { $0.id == conversationId } }
    private var scheduleId: String? {
        conversationId.hasPrefix("s:") ? String(conversationId.dropFirst(2)) : nil
    }
    private var latestTask: String? { row?.latestTask ?? details?.taskId }
    private var liveTaskID: String? {
        guard model.canSend, let details, details.taskId == latestTask,
              ["queued", "running", "verifying"].contains(details.state) else { return nil }
        return details.taskId
    }

    var body: some View {
        VStack(spacing: 0) {
            if let schedule {
                HStack(alignment: .top, spacing: 16) {
                    ScheduleSummary(row: schedule)
                        .frame(maxWidth: .infinity, alignment: .leading)
                    if ["active", "paused"].contains(schedule.status) {
                        ScheduleControls(row: schedule) { await model.refreshHome() }
                    }
                }
                .padding(.horizontal, 20)
                .padding(.vertical, 12)
                .background(WorkspaceStyle.surface)
                Divider()
            }
            ChatView(
                conversation: conversationId,
                latestTask: latestTask,
                working: details?.state == "running" || details?.state == "verifying",
                inputDisabled: latestTask == nil,
                taskDetail: details,
                taskActions: details.map(taskControlActions) ?? TaskControlActions()
            )
        }
        .sheet(isPresented: Binding(get: { skillDraft != nil }, set: { if !$0 { skillDraft = nil } })) {
            if let id = skillDraft { SkillPreviewView(id: id) }
        }
        .task(id: model.activityRevision) { await refreshDetails() }
        .task(id: liveTaskID) {
            guard let id = liveTaskID else { return }
            while !Task.isCancelled {
                try? await Task.sleep(for: .seconds(0.75))
                guard !Task.isCancelled, liveTaskID == id else { return }
                let revision = model.activityRevision
                let current = await model.store.taskDetail(id)
                if !Task.isCancelled, liveTaskID == id, revision == model.activityRevision, let current {
                    details = current
                }
            }
        }
    }

    private func refreshDetails() async {
        guard model.canSend else { return }
        if let scheduleId {
            let current = await model.store.schedules(scheduleId: scheduleId).first
            if !Task.isCancelled { schedule = current }
        }
        if let id = row?.latestTask ?? (conversationId.hasPrefix("t:") ? String(conversationId.dropFirst(2)) : nil) {
            let current = await model.store.taskDetail(id)
            if !Task.isCancelled, row?.latestTask == nil || row?.latestTask == id { details = current }
        }
    }

    private func taskControlActions(_ task: TaskDetail) -> TaskControlActions {
        TaskControlActions(
            actionInFlight: actionInFlight,
            actionError: actionError,
            onResume: { run { await model.store.resumeTask(task.taskId) } },
            onStop: { run { await model.store.stopTask(task.taskId) } },
            onUndo: {
                run {
                    let result = await model.store.undoTask(task.taskId)
                    if !result.ok, let reason = result.reasonKey {
                        let detail = model.t(reason)
                        if detail != reason { actionError = detail }
                    }
                    return result.ok
                }
            },
            onSummarizeSkill: {
                skillDraft = try await model.store.exportStart(taskId: task.taskId)
            }
        )
    }

    private func run(_ work: @escaping () async -> Bool) {
        guard !actionInFlight, model.canSend else { return }
        actionInFlight = true
        actionError = nil
        Task {
            defer { actionInFlight = false }
            if !(await work()), actionError == nil { actionError = model.t("action.failed") }
            await model.refreshHome()
        }
    }
}
