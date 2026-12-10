import Foundation
import MEgentCore
import SwiftUI

struct LedgerView: View {
    @Environment(AppModel.self) private var model
    @UIState private var items: [LedgerItem]?
    @UIState private var selectedDrawer = "all"
    @UIState private var selectedActionId: Int?
    @UIState private var busyUndoIds: Set<Int> = []
    @UIState private var undoMessages: [Int: String] = [:]

    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 16) {
                HStack(spacing: 10) {
                    Text(model.t("ledger.page.title"))
                        .font(.system(size: 16, weight: .semibold))
                        .accessibilityAddTraits(.isHeader)
                    Spacer()
                    Picker(model.t("import.drawer"), selection: $selectedDrawer) {
                        Text(model.t("ledger.filter.all")).tag("all")
                        Text(model.t("import.drawer.work")).tag("work")
                        Text(model.t("import.drawer.personal")).tag("personal")
                    }
                    .labelsHidden()
                    .frame(width: 120)
                }

                if model.quarantined {
                    WorkspaceNotice(text: model.t("conn.quarantine"), icon: "lock.shield")
                } else if model.canSend {
                    if let items {
                        if items.isEmpty {
                            WorkspacePanel(padding: 16, elevated: false) {
                                Text(model.t("ledger.page.empty"))
                                    .font(.system(size: 13))
                                    .foregroundStyle(.secondary)
                            }
                        } else {
                            LazyVStack(alignment: .leading, spacing: 10) {
                                ForEach(items) { row in
                                    rowCard(row)
                                }
                            }
                        }
                    } else {
                        ProgressView().controlSize(.small)
                    }
                }
            }
            .frame(maxWidth: 920, alignment: .topLeading)
            .padding(24)
            .frame(maxWidth: .infinity, alignment: .top)
        }
        .task(id: ReloadKey(revision: model.canSend ? model.activityRevision : -1, drawer: selectedDrawer)) {
            await reload()
        }
        .sheet(item: Binding(
            get: { selectedActionId.map(SheetActionID.init(id:)) },
            set: { selectedActionId = $0?.id }
        )) { entry in
            ActionDetailSheet(actionId: entry.id, showApprovals: true)
                .environment(model)
        }
    }

    private func rowCard(_ row: LedgerItem) -> some View {
        let statusKey = "ledger.status.\(row.status)"
        let localizedStatus = model.t(statusKey)
        let statusText = localizedStatus == statusKey ? row.status : localizedStatus

        return WorkspacePanel(padding: 14, elevated: false) {
            VStack(alignment: .leading, spacing: 8) {
                HStack(alignment: .firstTextBaseline, spacing: 10) {
                    Text(formatActionTimestamp(row.at, locale: model.lang))
                        .font(.system(size: 12, design: .monospaced))
                        .foregroundStyle(.secondary)
                    Text("·").foregroundStyle(.tertiary)
                    Text(row.summary)
                        .font(.system(size: 13, weight: .medium))
                        .frame(maxWidth: .infinity, alignment: .leading)
                    StatusPill(text: statusText, muted: true)
                    Button(model.t("card.view_full")) {
                        selectedActionId = row.id
                    }
                    .buttonStyle(ToolbarPillButtonStyle())
                    if row.kind == "file_write" && row.status == "ok" && undoMessages[row.id] == nil {
                        Button(model.t("ledger.undo_writeback")) {
                            undoWriteback(row.id)
                        }
                        .buttonStyle(ToolbarPillButtonStyle())
                        .disabled(busyUndoIds.contains(row.id) || !model.canSend)
                    }
                }
                .contentShape(Rectangle())
                .onTapGesture {
                    selectedActionId = row.id
                }

                if let msg = undoMessages[row.id] {
                    Text(msg)
                        .font(.system(size: 12))
                        .foregroundStyle(.secondary)
                }
            }
        }
    }

    private func reload() async {
        guard model.canSend else { items = nil; return }
        let drawer = selectedDrawer == "all" ? nil : selectedDrawer
        let fetched = await model.store.ledger(since: nil, drawer: drawer)
        guard !Task.isCancelled, model.canSend else { return }
        items = fetched
    }

    private func undoWriteback(_ actionId: Int) {
        guard !busyUndoIds.contains(actionId) else { return }
        busyUndoIds.insert(actionId)
        Task {
            defer { busyUndoIds.remove(actionId) }
            do {
                let res = try await model.store.undoWritebackResult(actionId)
                let restoredPart = String(format: model.t("ledger.undo_restored"), res.restored.count)
                if res.skipped.isEmpty {
                    undoMessages[actionId] = restoredPart
                } else {
                    let names = res.skipped.map { URL(fileURLWithPath: $0.to).lastPathComponent }.joined(separator: ", ")
                    let skippedPart = String(format: model.t("ledger.undo_skipped"), res.skipped.count, names)
                    undoMessages[actionId] = "\(restoredPart)；\(skippedPart)"
                }
                await model.refreshHome()
            } catch {
                undoMessages[actionId] = model.errorText(error)
            }
        }
    }

    private struct ReloadKey: Equatable {
        let revision: Int
        let drawer: String
    }

    private struct SheetActionID: Identifiable {
        let id: Int
    }
}
