import Foundation
import MEgentCore
import SwiftUI

struct SchedulesView: View {
    @Environment(AppModel.self) private var model
    @UIState private var schedules: [ScheduleRow]?

    var body: some View {
        ScrollView {
            LazyVStack(alignment: .leading, spacing: 13) {
                if model.quarantined {
                    WorkspaceNotice(text: model.t("conn.quarantine"), icon: "lock.shield")
                } else if model.canSend {
                    if let schedules {
                        if schedules.isEmpty {
                            WorkspacePanel(padding: 16, elevated: false) {
                                Text(model.t("schedules.page.empty"))
                                    .font(.system(size: 13))
                                    .foregroundStyle(.secondary)
                            }
                        }
                        ForEach(schedules, id: \.id) { row in
                            WorkspacePanel(padding: 17, elevated: false) {
                                VStack(alignment: .leading, spacing: 13) {
                                    ScheduleSummary(row: row)
                                    ScheduleControls(row: row) {
                                        await reload()
                                        await model.refreshHome()
                                    }
                                }
                            }
                        }
                    } else {
                        ProgressView().controlSize(.small)
                    }
                }
            }
            .frame(maxWidth: 760, alignment: .topLeading)
            .padding(24)
            .frame(maxWidth: .infinity, alignment: .top)
        }
        .task(id: model.canSend ? model.activityRevision : nil) { await reload() }
    }

    private func reload() async {
        guard model.canSend else { schedules = nil; return }
        let rows = await model.store.schedules()
        guard !Task.isCancelled, model.canSend else { return }
        schedules = rows
    }
}

struct ScheduleSummary: View {
    @Environment(AppModel.self) private var model
    let row: ScheduleRow

    var body: some View {
        VStack(alignment: .leading, spacing: 7) {
            HStack(alignment: .firstTextBaseline, spacing: 8) {
                Label(row.when, systemImage: row.kind == "reminder" ? "bell" : "calendar")
                    .font(.system(size: 14, weight: .semibold))
                Spacer(minLength: 0)
                if row.status == "paused" {
                    StatusPill(text: model.t("schedules.page.paused"), icon: "pause.fill", muted: true)
                }
            }
            Text(row.text)
                .font(.system(size: 13))
                .fixedSize(horizontal: false, vertical: true)
                .textSelection(.enabled)
            ViewThatFits(in: .horizontal) {
                HStack(spacing: 13) { scheduleFacts }
                VStack(alignment: .leading, spacing: 4) { scheduleFacts }
            }
            .font(.system(size: 11.5))
            .foregroundStyle(.secondary)
        }
    }

    @ViewBuilder
    private var scheduleFacts: some View {
        Text(model.t("import.drawer.\(row.drawer)"))
        Text(model.t(row.kind == "reminder" ? "schedules.page.reminder" : "schedules.page.task"))
        if !row.est.isEmpty {
            Text(String(format: model.t("schedules.page.estimate"), row.est))
        }
        if row.status == "active", let next = row.nextDueAt {
            let formatted = next.formatted(
                Date.FormatStyle(date: .abbreviated, time: .shortened).locale(Locale(identifier: model.lang))
            )
            Text(String(format: model.t("schedules.page.next"), formatted))
        } else {
            Text(model.t("schedules.page.no_next"))
        }
    }
}

struct ScheduleControls: View {
    @Environment(AppModel.self) private var model
    let row: ScheduleRow
    let onChanged: () async -> Void
    @UIState private var busy = false
    @UIState private var confirmDelete = false
    @UIState private var failed = false

    var body: some View {
        VStack(alignment: .leading, spacing: 7) {
            HStack(spacing: 8) {
                Button(model.t(row.status == "paused" ? "schedules.page.resume" : "schedules.page.pause")) {
                    update(delete: false)
                }
                .buttonStyle(ToolbarPillButtonStyle())
                .disabled(row.status != "active" && row.status != "paused")
                Button(model.t("schedules.page.delete"), role: .destructive) { confirmDelete = true }
                    .buttonStyle(ToolbarPillButtonStyle())
                if busy { ProgressView().controlSize(.mini) }
            }
            .disabled(busy || !model.canSend)
            if failed { WorkspaceNotice(text: model.t("action.failed")) }
        }
        .confirmationDialog(model.t("schedules.page.delete_confirm"), isPresented: $confirmDelete, titleVisibility: .visible) {
            Button(model.t("schedules.page.delete"), role: .destructive) { update(delete: true) }
        }
    }

    private func update(delete: Bool) {
        busy = true
        failed = false
        Task {
            defer { busy = false }
            let ok = if delete {
                await model.store.deleteSchedule(row.id)
            } else if row.status == "paused" {
                await model.store.resumeSchedule(row.id)
            } else {
                await model.store.pauseSchedule(row.id)
            }
            failed = !ok
            await onChanged()
        }
    }
}
