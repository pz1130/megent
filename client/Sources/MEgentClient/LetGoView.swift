import Foundation
import MEgentCore
import SwiftUI

struct LetGoView: View {
    @Environment(AppModel.self) private var model
    @UIState private var items: [LetGoItem]?
    @UIState private var busyIds: Set<String> = []
    @UIState private var errorMessage: String?

    var body: some View {
        VStack(alignment: .leading, spacing: 18) {
            if let errorMessage {
                WorkspaceNotice(text: errorMessage)
            }

            if !model.canSend {
                WorkspaceNotice(text: model.t(model.quarantined ? "conn.quarantine" : "conn.disconnected"))
            } else if let items {
                SettingsGroup(title: nil) {
                    if items.isEmpty {
                        SettingsRow(label: model.t("letgo.empty"))
                            .foregroundStyle(.secondary)
                    }
                    ForEach(Array(items.enumerated()), id: \.element.id) { index, item in
                        if index > 0 { SettingsDivider() }
                        SettingsRow(label: item.scene,
                                    detail: [model.t("import.drawer.\(item.drawer)"),
                                             item.decidedAt.map { formatActionTimestamp($0, locale: model.lang) }]
                                        .compactMap { $0 }.joined(separator: " · ")) {
                            Button(model.t("letgo.revoke")) { revoke(item.id) }
                                .buttonStyle(ToolbarPillButtonStyle())
                                .disabled(busyIds.contains(item.id))
                        }
                    }
                }
            } else {
                ProgressView().controlSize(.small)
            }
        }
        .task(id: model.canSend ? model.activityRevision : -1) { await reload() }
    }

    private func reload() async {
        guard model.canSend else { items = nil; return }
        let fetched = await model.store.letGoList()
        guard !Task.isCancelled, model.canSend else { return }
        items = fetched
    }

    private func revoke(_ id: String) {
        busyIds.insert(id)
        errorMessage = nil
        Task {
            defer { busyIds.remove(id) }
            let ok = await model.store.revokeLetGo(id)
            if !ok { errorMessage = model.t("action.failed") }
            await reload()
            await model.refreshHome()
        }
    }
}
