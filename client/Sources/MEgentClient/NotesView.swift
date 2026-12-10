import Foundation
import MEgentCore
import SwiftUI

struct NotesView: View {
    @Environment(AppModel.self) private var model
    @UIState private var notes: [NoteRow]?
    @UIState private var creatingIn: String?

    var body: some View {
        ScrollView {
            Group {
                if model.quarantined {
                    WorkspaceNotice(text: model.t("conn.quarantine"), icon: "lock.shield")
                } else if model.canSend {
                    if let notes {
                        HStack(alignment: .top, spacing: 18) {
                            drawer("work", icon: "briefcase", notes: notes)
                            drawer("personal", icon: "person", notes: notes)
                        }
                    } else {
                        ProgressView().controlSize(.small)
                    }
                }
            }
            .frame(maxWidth: 1000, alignment: .topLeading)
            .padding(24)
            .frame(maxWidth: .infinity, alignment: .top)
        }
        .task(id: model.canSend ? model.activityRevision : nil) { await reload() }
    }

    private func drawer(_ name: String, icon: String, notes: [NoteRow]) -> some View {
        let rows = notes.filter { $0.drawer == name }
        return LazyVStack(alignment: .leading, spacing: 11) {
            HStack(spacing: 8) {
                Label(model.t("import.drawer.\(name)"), systemImage: icon)
                    .font(.system(size: 14, weight: .semibold))
                    .accessibilityAddTraits(.isHeader)
                Spacer(minLength: 0)
                Button(model.t("notes.page.new")) { creatingIn = name }
                    .buttonStyle(ToolbarPillButtonStyle())
                    .disabled(!model.canSend || creatingIn == name)
            }
            if creatingIn == name {
                NoteEditor(drawer: name, row: nil) { saved in
                    creatingIn = nil
                    if saved { await reload() }
                }
            }
            if rows.isEmpty && creatingIn != name {
                WorkspacePanel(padding: 13, elevated: false) {
                    Text(model.t("notes.page.empty"))
                        .font(.system(size: 12.5))
                        .foregroundStyle(.secondary)
                }
            }
            ForEach(rows, id: \.id) { row in
                NoteCard(row: row, onChanged: reload)
            }
        }
        .frame(maxWidth: .infinity, alignment: .topLeading)
    }

    private func reload() async {
        guard model.canSend else { notes = nil; return }
        let rows = await model.store.notes()
        guard !Task.isCancelled, model.canSend else { return }
        notes = rows
    }
}

private struct NoteCard: View {
    @Environment(AppModel.self) private var model
    let row: NoteRow
    let onChanged: () async -> Void
    @UIState private var busy = false
    @UIState private var confirmDelete = false
    @UIState private var errorKey: String?
    @UIState private var editing = false

    var body: some View {
        if editing {
            NoteEditor(drawer: row.drawer, row: row) { saved in
                editing = false
                if saved { await onChanged() }
            }
        } else {
            card
        }
    }

    private var card: some View {
        WorkspacePanel(padding: 15, elevated: false) {
            VStack(alignment: .leading, spacing: 9) {
                HStack(alignment: .firstTextBaseline, spacing: 8) {
                    Text(row.topic)
                        .font(.system(size: 14, weight: .semibold))
                        .fixedSize(horizontal: false, vertical: true)
                    if row.byUser {
                        StatusPill(text: model.t("notes.page.by_user"), muted: true)
                    }
                    Spacer(minLength: 0)
                    if row.status == "void" {
                        StatusPill(text: model.t("notes.page.voided"), muted: true)
                    }
                }
                Text(row.content)
                    .font(.system(size: 13))
                    .fixedSize(horizontal: false, vertical: true)
                    .textSelection(.enabled)
                Text(lastUsed)
                    .font(.system(size: 11.5))
                    .foregroundStyle(.secondary)
                HStack(spacing: 8) {
                    Button(model.t("notes.page.edit")) { errorKey = nil; editing = true }
                        .buttonStyle(ToolbarPillButtonStyle())
                    if row.status == "active" {
                        Button(model.t("notes.page.void")) { update(delete: false) }
                            .buttonStyle(ToolbarPillButtonStyle())
                    } else if row.status == "void" {
                        Button(model.t("notes.page.restore")) { restore() }
                            .buttonStyle(ToolbarPillButtonStyle())
                    }
                    Button(model.t("notes.page.delete"), role: .destructive) { confirmDelete = true }
                        .buttonStyle(ToolbarPillButtonStyle())
                    if busy { ProgressView().controlSize(.mini) }
                }
                .disabled(busy || !model.canSend)
                if let errorKey { WorkspaceNotice(text: model.t(errorKey)) }
            }
        }
        .confirmationDialog(model.t("notes.page.delete_confirm"), isPresented: $confirmDelete, titleVisibility: .visible) {
            Button(model.t("notes.page.delete"), role: .destructive) { update(delete: true) }
        }
    }

    private var lastUsed: String {
        guard let raw = row.lastUsedAt else { return model.t("notes.page.never_used") }
        let parser = ISO8601DateFormatter()
        parser.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
        let fractionalDate = parser.date(from: raw)
        parser.formatOptions = [.withInternetDateTime]
        let formatted = (fractionalDate ?? parser.date(from: raw))?.formatted(
            Date.FormatStyle(date: .abbreviated, time: .omitted).locale(Locale(identifier: model.lang))
        ) ?? raw
        return String(format: model.t("notes.page.last_used"), formatted)
    }

    private func update(delete: Bool) {
        busy = true
        errorKey = nil
        Task {
            defer { busy = false }
            let ok = if delete {
                await model.store.deleteNote(row.id)
            } else {
                await model.store.voidNote(row.id)
            }
            if !ok { errorKey = "action.failed" }
            await onChanged()
        }
    }

    private func restore() {
        busy = true
        errorKey = nil
        Task {
            defer { busy = false }
            let result = await model.store.restoreNote(id: row.id, baseVersion: row.version)
            if !result.ok { errorKey = result.reasonKey ?? "action.failed" }
            await onChanged()
        }
    }
}

/// 新建或修改一条经验的编辑卡。row 为 nil 时是新建。
private struct NoteEditor: View {
    @Environment(AppModel.self) private var model
    let drawer: String
    let row: NoteRow?
    let onDone: (_ saved: Bool) async -> Void
    @UIState private var topic: String
    @UIState private var content: String
    @UIState private var busy = false
    @UIState private var errorKey: String?
    private let maxChars = 300

    init(drawer: String, row: NoteRow?, onDone: @escaping (_ saved: Bool) async -> Void) {
        self.drawer = drawer
        self.row = row
        self.onDone = onDone
        _topic = UIState(initialValue: row?.topic ?? "")
        _content = UIState(initialValue: row?.content ?? "")
    }

    private var tooLong: Bool { content.count > maxChars }
    private var canSave: Bool {
        !busy && model.canSend && !tooLong
            && !topic.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
            && !content.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
    }

    var body: some View {
        WorkspacePanel(padding: 15, elevated: false) {
            VStack(alignment: .leading, spacing: 9) {
                TextField(model.t("notes.page.topic"), text: $topic)
                    .textFieldStyle(.roundedBorder)
                    .font(.system(size: 13.5, weight: .semibold))
                    .accessibilityLabel(model.t("notes.page.topic"))
                ZStack(alignment: .topLeading) {
                    TextEditor(text: $content)
                        .font(.system(size: 13))
                        .scrollContentBackground(.hidden)
                        .frame(minHeight: 90)
                        .padding(4)
                        .accessibilityLabel(model.t("notes.page.content"))
                    if content.isEmpty {
                        Text(model.t("notes.page.content_hint"))
                            .font(.system(size: 13))
                            .foregroundStyle(.tertiary)
                            .padding(.horizontal, 9)
                            .padding(.vertical, 4)
                            .allowsHitTesting(false)
                    }
                }
                .background(WorkspaceStyle.surface, in: RoundedRectangle(cornerRadius: 6))
                .overlay {
                    RoundedRectangle(cornerRadius: 6)
                        .strokeBorder(tooLong ? Color.red : WorkspaceStyle.line, lineWidth: 0.75)
                        .allowsHitTesting(false)
                }
                HStack(spacing: 8) {
                    Text(String(format: model.t("notes.page.count"), content.count, maxChars))
                        .font(.system(size: 11.5).monospacedDigit())
                        .foregroundStyle(tooLong ? Color.red : Color.secondary)
                    Spacer(minLength: 0)
                    if busy { ProgressView().controlSize(.mini) }
                    Button(model.t("common.cancel")) { Task { await onDone(false) } }
                        .buttonStyle(ToolbarPillButtonStyle())
                        .disabled(busy)
                    Button(model.t("notes.page.save")) { save() }
                        .buttonStyle(ToolbarPillButtonStyle())
                        .keyboardShortcut(.return, modifiers: .command)
                        .disabled(!canSave)
                }
                if let errorKey {
                    WorkspaceNotice(text: model.t(errorKey))
                }
            }
        }
    }

    private func save() {
        guard canSave else { return }
        busy = true
        errorKey = nil
        Task {
            defer { busy = false }
            let result = if let row {
                await model.store.updateNote(id: row.id, topic: topic, content: content, baseVersion: row.version)
            } else {
                await model.store.createNote(drawer: drawer, topic: topic, content: content)
            }
            if result.ok {
                await onDone(true)
            } else {
                errorKey = result.reasonKey ?? "action.failed"
            }
        }
    }
}
