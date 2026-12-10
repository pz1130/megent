import MEgentCore
import SwiftUI

/// Settings → Storage: how much space MEgent uses, cleaning up drafts it no longer needs,
/// and conversations deleted from the sidebar (they are archived and can be restored).
struct StorageView: View {
    @Environment(AppModel.self) private var model
    @UIState private var usage: StorageUsage?
    @UIState private var deleted: [DeletedConversation]?
    @UIState private var busy = false
    @UIState private var confirmClean = false
    @UIState private var notice: String?
    @UIState private var errorMessage: String?

    private func t(_ key: String) -> String { model.t(key) }

    var body: some View {
        VStack(alignment: .leading, spacing: 22) {
            if let errorMessage { WorkspaceNotice(text: errorMessage) }
            if let notice { WorkspaceNotice(text: notice) }

            if !model.canSend {
                WorkspaceNotice(text: t(model.quarantined ? "conn.quarantine" : "conn.disconnected"))
            } else {
                usageGroup
                cleanGroup
                deletedGroup
            }
        }
        .task(id: model.canSend) { await reload() }
        .alert(t("storage.clean_confirm"), isPresented: $confirmClean) {
            Button(t("storage.clean"), role: .destructive) { clean() }
            Button(t("common.cancel"), role: .cancel) {}
        } message: {
            Text(String(format: t("storage.clean_confirm_detail"), usage?.backupKeep ?? 3))
        }
    }

    private var usageGroup: some View {
        SettingsGroup(title: t("storage.usage"), footer: t("storage.usage_footer")) {
            if let u = usage?.usage {
                let rows: [(String, Int64)] = [
                    ("storage.part.chats", u.chats), ("storage.part.task_files", u.taskFiles),
                    ("storage.part.delivered", u.delivered), ("storage.part.snapshots", u.snapshots),
                    ("storage.part.backups", u.backups), ("storage.part.other", u.other),
                ]
                ForEach(rows, id: \.0) { key, bytes in
                    SettingsRow(label: t(key), detail: t(key + "_hint"), detailIsHint: true) { sizeText(bytes) }
                    SettingsDivider()
                }
                SettingsRow(label: t("storage.total")) {
                    sizeText(u.total).fontWeight(.semibold)
                }
            } else {
                SettingsRow(label: t("settings.loading")).foregroundStyle(.secondary)
            }
        }
    }

    private var cleanGroup: some View {
        SettingsGroup(title: t("storage.clean_title"),
                      footer: String(format: t("storage.clean_footer"), usage?.cleanDays ?? 90)) {
            SettingsRow(label: t("storage.cleanable"),
                        detail: String(format: t("storage.cleanable_detail"), usage?.cleanableTasks ?? 0)) {
                Button(t("storage.clean")) { confirmClean = true }
                    .buttonStyle(ToolbarPillButtonStyle())
                    .disabled(busy || usage == nil)
            }
        }
    }

    private var deletedGroup: some View {
        SettingsGroup(title: t("storage.deleted"), footer: t("storage.deleted_footer")) {
            if let deleted {
                if deleted.isEmpty {
                    SettingsRow(label: t("storage.deleted_empty")).foregroundStyle(.secondary)
                }
                ForEach(Array(deleted.enumerated()), id: \.element.id) { index, conv in
                    if index > 0 { SettingsDivider() }
                    SettingsRow(label: conv.title.isEmpty ? t("home.chat") : conv.title,
                                detail: String(format: t("storage.deleted_at"),
                                               formatActionTimestamp(conv.deletedAt, locale: model.lang))) {
                        Button(t("storage.restore")) { restore(conv.id) }
                            .buttonStyle(ToolbarPillButtonStyle())
                            .disabled(busy)
                    }
                }
            } else {
                SettingsRow(label: t("settings.loading")).foregroundStyle(.secondary)
            }
        }
    }

    private func sizeText(_ bytes: Int64) -> some View {
        Text(ByteCountFormatter.string(fromByteCount: bytes, countStyle: .file))
            .font(.system(size: 13).monospacedDigit())
            .foregroundStyle(.secondary)
    }

    private func reload() async {
        guard model.canSend else { return }
        do {
            usage = try await model.store.storageUsage()
            deleted = try await model.store.deletedConversations()
            errorMessage = nil
        } catch {
            errorMessage = model.errorText(error)
        }
    }

    private func clean() {
        busy = true; notice = nil; errorMessage = nil
        Task {
            defer { busy = false }
            do {
                let r = try await model.store.cleanStorage()
                notice = String(format: t("storage.cleaned"), r.tasks, r.backups,
                                ByteCountFormatter.string(fromByteCount: r.freed, countStyle: .file))
                await reload()
            } catch {
                errorMessage = model.errorText(error)
            }
        }
    }

    private func restore(_ id: String) {
        busy = true; errorMessage = nil
        Task {
            defer { busy = false }
            if await model.store.restoreConversation(id) {
                await model.refreshHome()
                await reload()
            } else {
                errorMessage = t("action.failed")
            }
        }
    }
}
