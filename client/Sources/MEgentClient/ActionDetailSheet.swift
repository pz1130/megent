import Foundation
import MEgentCore
import SwiftUI

struct ActionDetailSheet: View {
    @Environment(AppModel.self) private var model
    @Environment(\.dismiss) private var dismiss
    let actionId: Int
    var showApprovals = true
    @UIState private var detail: ActionDetail?
    @UIState private var loading = true

    var body: some View {
        VStack(spacing: 0) {
            HStack {
                Text(model.t("action.detail.title"))
                    .font(.system(size: 15, weight: .semibold))
                Spacer()
                Button(model.t("common.close")) { dismiss() }
                    .buttonStyle(ToolbarPillButtonStyle())
            }
            .padding(.horizontal, 20)
            .padding(.vertical, 14)
            .background(WorkspaceStyle.surface)

            Divider()

            ScrollView {
                VStack(alignment: .leading, spacing: 14) {
                    if loading {
                        ProgressView().controlSize(.small)
                    } else if let detail {
                        headerMeta(detail)
                        contentBody(detail)
                        if showApprovals && !detail.approvals.isEmpty {
                            approvalsSection(detail.approvals)
                        }
                        if let receipt = detail.receipt, !receipt.isEmpty {
                            metaPanel(title: model.t("action.detail.receipt")) {
                                Text(receipt)
                                    .font(.system(size: 12, design: .monospaced))
                                    .textSelection(.enabled)
                                    .frame(maxWidth: .infinity, alignment: .leading)
                            }
                        }
                    } else {
                        WorkspaceNotice(text: model.t("action.detail.unavailable"))
                    }
                }
                .padding(20)
                .frame(maxWidth: .infinity, alignment: .leading)
            }
        }
        .frame(width: 620, height: 520)
        .background(WorkspaceStyle.canvas)
        .task(id: actionId) {
            loading = true
            detail = await model.store.actionDetail(actionId)
            loading = false
        }
    }

    private func headerMeta(_ d: ActionDetail) -> some View {
        HStack(spacing: 8) {
            if let summary = d.summary, !summary.isEmpty {
                Text(summary)
                    .font(.system(size: 13.5, weight: .semibold))
                    .frame(maxWidth: .infinity, alignment: .leading)
            }
            StatusPill(text: statusLabel(d.status), muted: true)
        }
    }

    @ViewBuilder
    private func contentBody(_ d: ActionDetail) -> some View {
        switch d.kind {
        case "mail_send":
            mailSendBody(d.content)
        case "mail_trash":
            mailTrashBody(d.content)
        case "connector_call":
            connectorCallBody(d.content)
        case "file_write":
            fileWriteBody(d.content)
        default:
            metaPanel(title: model.t("action.detail.content")) {
                Text(prettyJSON(d.content))
                    .font(.system(size: 12, design: .monospaced))
                    .textSelection(.enabled)
                    .frame(maxWidth: .infinity, alignment: .leading)
            }
        }
    }

    private func mailSendBody(_ content: JSONValue) -> some View {
        let to = content["to"]?.arrayValue?.compactMap(\.stringValue).joined(separator: ", ") ?? ""
        let cc = content["cc"]?.arrayValue?.compactMap(\.stringValue).joined(separator: ", ") ?? ""
        let subject = content["subject"]?.stringValue ?? ""
        let body = content["body"]?.stringValue ?? ""
        let attachments = content["attachments"]?.arrayValue ?? []

        return VStack(alignment: .leading, spacing: 12) {
            metaPanel(title: model.t("action.detail.mail_headers")) {
                VStack(alignment: .leading, spacing: 6) {
                    if !to.isEmpty { detailRow(model.t("action.detail.to"), to) }
                    if !cc.isEmpty { detailRow(model.t("action.detail.cc"), cc) }
                    if !subject.isEmpty { detailRow(model.t("action.detail.subject"), subject) }
                }
            }
            metaPanel(title: model.t("action.detail.body")) {
                Text(body)
                    .font(.system(size: 13))
                    .lineSpacing(3)
                    .textSelection(.enabled)
                    .frame(maxWidth: .infinity, alignment: .leading)
            }
            if !attachments.isEmpty {
                metaPanel(title: model.t("action.detail.attachments")) {
                    VStack(alignment: .leading, spacing: 4) {
                        ForEach(Array(attachments.enumerated()), id: \.offset) { _, att in
                            let name = att["name"]?.stringValue ?? ""
                            let size = att["size"]?.intValue.map(formatBytes)
                            HStack {
                                Label(name, systemImage: "paperclip")
                                Spacer()
                                if let size {
                                    Text(size)
                                        .font(.caption.monospacedDigit())
                                        .foregroundStyle(.secondary)
                                }
                            }
                            .font(.system(size: 12.5))
                        }
                    }
                }
            }
        }
    }

    private func mailTrashBody(_ content: JSONValue) -> some View {
        let trash = content["trash"]?.stringValue ?? ""
        let items = content["items"]?.arrayValue ?? []

        return metaPanel(title: model.t("action.detail.trash_items")) {
            VStack(alignment: .leading, spacing: 8) {
                if !trash.isEmpty {
                    detailRow(model.t("action.detail.trash_folder"), trash)
                }
                ForEach(Array(items.enumerated()), id: \.offset) { _, item in
                    let subj = item["subject"]?.stringValue ?? ""
                    let from = item["from"]?.stringValue ?? ""
                    let sent = item["sent_at"]?.stringValue ?? ""
                    VStack(alignment: .leading, spacing: 2) {
                        Text(subj.isEmpty ? "—" : subj)
                            .font(.system(size: 12.5, weight: .semibold))
                        Text([from, sent].filter { !$0.isEmpty }.joined(separator: " · "))
                            .font(.system(size: 11.5))
                            .foregroundStyle(.secondary)
                    }
                    .frame(maxWidth: .infinity, alignment: .leading)
                    .padding(.vertical, 3)
                }
            }
        }
    }

    private func connectorCallBody(_ content: JSONValue) -> some View {
        let cid = content["connector_id"]?.stringValue ?? ""
        let fn = content["function"]?.stringValue ?? ""
        let args = content["arguments"] ?? .object([:])

        return metaPanel(title: model.t("action.detail.connector_call")) {
            VStack(alignment: .leading, spacing: 8) {
                if !cid.isEmpty { detailRow(model.t("action.detail.connector"), cid) }
                if !fn.isEmpty { detailRow(model.t("action.detail.function"), fn) }
                Text(prettyJSON(args))
                    .font(.system(size: 12, design: .monospaced))
                    .textSelection(.enabled)
                    .frame(maxWidth: .infinity, alignment: .leading)
                    .padding(10)
                    .background(WorkspaceStyle.canvas, in: RoundedRectangle(cornerRadius: 8))
            }
        }
    }

    private func fileWriteBody(_ content: JSONValue) -> some View {
        let items = content["items"]?.arrayValue ?? []
        return VStack(alignment: .leading, spacing: 12) {
            if let reason = content["reason"]?.stringValue, !reason.isEmpty {
                detailRow(model.t("action.detail.reason"), reason)
            }
            ForEach(Array(items.enumerated()), id: \.offset) { _, item in
                let toPath = item["to"]?.stringValue ?? ""
                let isNew = item["before_sha256"] == nil || item["before_sha256"] == .null
                let diff = item["diff"]?.stringValue ?? ""
                metaPanel(title: toPath.isEmpty ? "—" : toPath) {
                    VStack(alignment: .leading, spacing: 8) {
                        HStack(spacing: 8) {
                            StatusPill(
                                text: model.t(isNew ? "action.detail.file_new" : "action.detail.file_overwrite"),
                                muted: true
                            )
                            if let size = item["size"]?.intValue {
                                Text(formatBytes(size))
                                    .font(.caption.monospacedDigit())
                                    .foregroundStyle(.secondary)
                            }
                        }
                        if !diff.isEmpty {
                            ScrollView(.horizontal) {
                                Text(diff)
                                    .font(.system(size: 11.5, design: .monospaced))
                                    .textSelection(.enabled)
                                    .frame(maxWidth: .infinity, alignment: .leading)
                            }
                            .padding(10)
                            .background(WorkspaceStyle.canvas, in: RoundedRectangle(cornerRadius: 8))
                        }
                    }
                }
            }
        }
    }

    private func approvalsSection(_ approvals: [ApprovalRecord]) -> some View {
        metaPanel(title: model.t("action.detail.approvals")) {
            VStack(alignment: .leading, spacing: 8) {
                ForEach(Array(approvals.enumerated()), id: \.offset) { _, ap in
                    let bits = [
                        ap.cardId,
                        ap.decidedVia.map { model.t("via.\($0)") != "via.\($0)" ? model.t("via.\($0)") : $0 },
                        ap.approvedAt.map { formatActionTimestamp($0, locale: model.lang) },
                        ap.status,
                        ap.voidReason,
                    ].compactMap { $0 }
                    Text(bits.joined(separator: " · "))
                        .font(.system(size: 12))
                        .foregroundStyle(.secondary)
                        .textSelection(.enabled)
                }
            }
        }
    }

    private func metaPanel<Content: View>(title: String, @ViewBuilder content: () -> Content) -> some View {
        WorkspacePanel(padding: 14, elevated: false) {
            VStack(alignment: .leading, spacing: 8) {
                Text(title)
                    .font(.system(size: 12, weight: .semibold))
                    .foregroundStyle(.secondary)
                content()
            }
        }
    }

    private func detailRow(_ label: String, _ value: String) -> some View {
        HStack(alignment: .top, spacing: 8) {
            Text(label)
                .font(.system(size: 12, weight: .semibold))
                .foregroundStyle(.secondary)
                .frame(width: 72, alignment: .leading)
            Text(value)
                .font(.system(size: 12.5))
                .textSelection(.enabled)
                .frame(maxWidth: .infinity, alignment: .leading)
        }
    }

    private func statusLabel(_ status: String) -> String {
        let key = "ledger.status.\(status)"
        let localized = model.t(key)
        return localized == key ? status : localized
    }

    private func formatBytes(_ n: Int) -> String {
        if n < 1024 { return "\(n) B" }
        if n < 1024 * 1024 { return String(format: "%.1f KB", Double(n) / 1024.0) }
        return String(format: "%.1f MB", Double(n) / (1024.0 * 1024.0))
    }

    private func prettyJSON(_ value: JSONValue) -> String {
        guard let data = try? JSONEncoder.sorted.encode(value),
              let obj = try? JSONSerialization.jsonObject(with: data),
              let pretty = try? JSONSerialization.data(withJSONObject: obj, options: [.prettyPrinted, .sortedKeys]),
              let text = String(data: pretty, encoding: .utf8) else {
            return "{}"
        }
        return text
    }
}

func formatActionTimestamp(_ iso: String, locale: String) -> String {
    guard let date = (try? Date(iso, strategy: .iso8601.time(includingFractionalSeconds: true)))
        ?? (try? Date(iso, strategy: .iso8601)) else {
        return iso
    }
    return date.formatted(Date.FormatStyle(date: .abbreviated, time: .shortened).locale(Locale(identifier: locale)))
}
