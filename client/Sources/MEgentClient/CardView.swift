import AppKit
import MEgentCore
import SwiftUI

struct CardView: View {
    @Environment(AppModel.self) private var model
    let card: CardModel
    var compact = false
    var highlighted = false
    /// Drawn as a row inside another card (the home page's reminder card): no frame, border or shadow of its own.
    var embedded = false
    @UIState private var busy = false
    @UIState private var resolved = false
    @UIState private var message: String?
    @UIState private var typedReply = ""
    @UIState private var detailSheetActionId: Int?
    @UIState private var cardScreenshot: NSImage?
    @UIState private var imageLoaded = false
    @UIState private var showFullScreenshot = false
    @FocusState private var replyFocused: Bool

    private static let approvalKinds: Set<String> = [
        "mail_send", "mail_trash", "connector_call", "file_write", "computer_act", "computer_upload",
    ]
    private static let screenshotKinds: Set<String> = ["computer_act", "computer_upload"]
    private var isOpen: Bool { card.status == "open" && !resolved }
    private var showsFullDetail: Bool { Self.approvalKinds.contains(card.kind) && card.actionId != nil }
    private var hasScreenshot: Bool { Self.screenshotKinds.contains(card.kind) }
    /// 打字卡上的「返回」放在输入框那一行，不跟其他选项挤一起
    private var backOption: CardOptionModel? {
        card.freeText ? card.options.first { $0.id == "back" } : nil
    }
    private var rowOptions: [CardOptionModel] {
        card.options.filter { $0.id != backOption?.id }
    }
    /// 修改习惯：标题 + 原来的说法单独一块，输入框里预填原文
    private var editsDraft: Bool { isOpen && card.draft != nil }
    private var canSendReply: Bool {
        !busy && model.canSend && !typedReply.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
    }

    var body: some View {
        WorkspacePanel(
            padding: embedded ? 14 : (compact ? 13 : 15),
            cornerRadius: 14,
            background: embedded ? .clear : WorkspaceStyle.surface,
            borderColor: embedded ? .clear : (highlighted && isOpen ? WorkspaceStyle.lineStrong : WorkspaceStyle.line),
            borderWidth: embedded ? 0 : (highlighted && isOpen ? 1.15 : 0.75),
            elevated: !embedded
        ) {
            VStack(alignment: .leading, spacing: 11) {
                HStack(alignment: .top, spacing: 10) {
                    WorkspaceIcon(
                        symbol: editsDraft ? "pencil.line" : (isOpen ? "checklist" : "checkmark.circle"),
                        inverted: isOpen && highlighted,
                        size: 28
                    )
                    promptView
                        .frame(maxWidth: .infinity, alignment: .leading)

                    if !isOpen {
                        StatusPill(
                            text: model.t("card.handled"),
                            icon: "checkmark",
                            muted: true
                        )
                    } else if busy {
                        ProgressView().controlSize(.small)
                    }
                }

                if let examples = card.examples, !examples.isEmpty {
                    examplesRow(examples)
                        .padding(.leading, 38)
                }

                if hasScreenshot {
                    screenshotRow
                        .padding(.leading, 38)
                }

                if let message {
                    Text(message)
                        .font(.system(size: 12))
                        .foregroundStyle(.secondary)
                        .padding(.leading, 38)
                }

                if isOpen {
                    VStack(alignment: .leading, spacing: 9) {
                        if !rowOptions.isEmpty || showsFullDetail {
                            Group {
                                if compact {
                                    VStack(alignment: .leading, spacing: 7) { options }
                                } else {
                                    ViewThatFits(in: .horizontal) {
                                        HStack(spacing: 8) { options }
                                        VStack(alignment: .leading, spacing: 7) { options }
                                    }
                                }
                            }
                        }

                        if card.freeText {
                            replyBox
                        }
                    }
                    .padding(.leading, 38)
                } else if showsFullDetail, let aid = card.actionId {
                    Button(model.t("card.view_full")) {
                        detailSheetActionId = aid
                    }
                    .buttonStyle(ToolbarPillButtonStyle())
                    .padding(.leading, 38)
                }
            }
        }
        .sheet(item: Binding(
            get: { detailSheetActionId.map(SheetAction.init(id:)) },
            set: { detailSheetActionId = $0?.id }
        )) { target in
            ActionDetailSheet(actionId: target.id, showApprovals: false)
                .environment(model)
        }
        .sheet(isPresented: $showFullScreenshot) {
            if let img = cardScreenshot {
                VStack(spacing: 12) {
                    Image(nsImage: img)
                        .resizable()
                        .aspectRatio(contentMode: .fit)
                        .frame(maxWidth: 1100, maxHeight: 750)
                    Button(model.t("card.close_image")) { showFullScreenshot = false }
                        .buttonStyle(ToolbarPillButtonStyle())
                }
                .padding(20)
            }
        }
        .task(id: card.id) {
            guard card.status == "open", let draft = card.draft else { return }
            if typedReply.isEmpty { typedReply = draft }
            replyFocused = true
        }
        .task(id: "\(card.id)-\(card.status)") {
            guard hasScreenshot else { return }
            if let data = await model.store.cardImage(cardId: card.id), let img = NSImage(data: data) {
                cardScreenshot = img
            } else {
                cardScreenshot = nil
            }
            imageLoaded = true
        }
    }

    @ViewBuilder
    private var promptView: some View {
        if editsDraft, let draft = card.draft {
            VStack(alignment: .leading, spacing: 8) {
                Text(model.t("card.edit_title"))
                    .font(.system(size: 13.5, weight: .semibold))
                HStack(alignment: .firstTextBaseline, spacing: 8) {
                    Text(model.t("card.edit_original"))
                        .font(.system(size: 11, weight: .medium))
                        .foregroundStyle(.secondary)
                        .padding(.horizontal, 6)
                        .padding(.vertical, 2)
                        .background(WorkspaceStyle.surfaceMuted, in: Capsule())
                    Text(draft)
                        .font(.system(size: 12.5))
                        .foregroundStyle(.secondary)
                        .lineSpacing(2.5)
                        .fixedSize(horizontal: false, vertical: true)
                        .textSelection(.enabled)
                }
            }
            .padding(.top, 3)
        } else {
            Text(card.prompt)
                .font(.system(size: 13.5))
                .lineSpacing(3)
                .fixedSize(horizontal: false, vertical: true)
                .textSelection(.enabled)
        }
    }

    /// 打字回答：像发送框一样的一块，下面一行是「回车发送 … 返回 / 发送」
    private var replyBox: some View {
        VStack(alignment: .leading, spacing: 8) {
            TextField(model.t("card.free_text_placeholder"), text: $typedReply, axis: .vertical)
                .textFieldStyle(.plain)
                .font(.system(size: 13))
                .lineSpacing(2.5)
                .lineLimit(1...6)
                .focused($replyFocused)
                .onSubmit { sendTypedReply() }
                .disabled(busy || !model.canSend)

            HStack(spacing: 8) {
                Text(model.t("card.enter_to_send"))
                    .font(.system(size: 11))
                    .foregroundStyle(.tertiary)
                    .featureHint()
                Spacer(minLength: 8)
                if let back = backOption {
                    Button {
                        answer(back.id)
                    } label: {
                        Label(back.label, systemImage: "arrow.uturn.backward")
                    }
                    .buttonStyle(ToolbarPillButtonStyle())
                    .disabled(busy || !model.canSend)
                }
                Button {
                    sendTypedReply()
                } label: {
                    Label(model.t("chat.send"), systemImage: "arrow.up")
                }
                .buttonStyle(PrimaryBrandButtonStyle(compact: true))
                .disabled(!canSendReply)
            }
        }
        .padding(.horizontal, 12)
        .padding(.top, 10)
        .padding(.bottom, 8)
        .background(WorkspaceStyle.surfaceElevated, in: RoundedRectangle(cornerRadius: 12, style: .continuous))
        .overlay {
            RoundedRectangle(cornerRadius: 12, style: .continuous)
                .strokeBorder(
                    replyFocused ? WorkspaceStyle.ink.opacity(0.38) : WorkspaceStyle.lineStrong,
                    lineWidth: replyFocused ? 1 : 0.75
                )
                .allowsHitTesting(false)
        }
        .shadow(color: WorkspaceStyle.shadow, radius: replyFocused ? 8 : 4, x: 0, y: 2)
        .contentShape(Rectangle())
        .onTapGesture { replyFocused = true }
        .animation(.easeOut(duration: 0.14), value: replyFocused)
    }

    @ViewBuilder
    private var screenshotRow: some View {
        if let img = cardScreenshot {
            Button { showFullScreenshot = true } label: {
                Image(nsImage: img)
                    .resizable()
                    .aspectRatio(contentMode: .fit)
                    .frame(maxWidth: 360, maxHeight: 160)
                    .clipShape(RoundedRectangle(cornerRadius: 8))
                    .overlay(RoundedRectangle(cornerRadius: 8).stroke(WorkspaceStyle.line, lineWidth: 0.75))
            }
            .buttonStyle(.plain)
            .help(model.t("card.view_image"))
        } else if imageLoaded {
            Text(model.t("card.image_gone"))
                .font(.caption)
                .foregroundStyle(.secondary)
        }
    }

    @ViewBuilder
    private func examplesRow(_ refs: [String]) -> some View {
        ScrollView(.horizontal, showsIndicators: false) {
            HStack(spacing: 6) {
                ForEach(Array(refs.enumerated()), id: \.offset) { _, ref in
                    if ref.hasPrefix("entry:") {
                        Button {
                            Task { await model.openEntry(ref) }
                        } label: {
                            Label(ref, systemImage: "arrow.up.forward.app")
                                .font(.system(size: 11.5, weight: .medium))
                                .padding(.horizontal, 8)
                                .padding(.vertical, 4)
                                .background(WorkspaceStyle.surfaceMuted, in: Capsule())
                        }
                        .buttonStyle(.plain)
                        .disabled(!model.canSend)
                    } else {
                        Text(ref)
                            .font(.system(size: 11.5))
                            .foregroundStyle(.secondary)
                            .padding(.horizontal, 8)
                            .padding(.vertical, 4)
                            .background(WorkspaceStyle.canvas, in: Capsule())
                    }
                }
            }
        }
    }

    @ViewBuilder
    private var options: some View {
        ForEach(rowOptions, id: \.id) { option in
            CardOptionButton(label: option.label) {
                answer(option.id)
            }
            .disabled(busy || !model.canSend)
        }
        if showsFullDetail, let aid = card.actionId {
            Button(model.t("card.view_full")) {
                detailSheetActionId = aid
            }
            .buttonStyle(ToolbarPillButtonStyle())
        }
    }

    private func answer(_ optionID: String) {
        busy = true
        message = nil
        Task {
            defer { busy = false }
            do {
                let result = try await model.call("card.answer", [
                    "card_id": .string(card.id), "option_id": .string(optionID),
                ])
                resolved = true
                if result["accepted"]?.boolValue == false {
                    message = model.t("card.already_handled")
                }
                await model.refreshHome()
            } catch {
                message = model.errorText(error)
            }
        }
    }

    private func sendTypedReply() {
        let trimmed = typedReply.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else { return }
        busy = true
        message = nil
        Task {
            defer { busy = false }
            let accepted = await model.store.answerCard(card.id, text: trimmed)
            if accepted {
                resolved = true
                typedReply = ""
                await model.refreshHome()
            } else {
                message = model.t("action.failed")
            }
        }
    }

    private struct SheetAction: Identifiable {
        let id: Int
    }
}

private struct CardOptionButton: View {
    @Environment(\.isEnabled) private var enabled
    let label: String
    let action: () -> Void
    @UIState private var hovered = false

    var body: some View {
        Button(action: action) {
            Text(label)
                .font(.system(size: 12.5, weight: .medium))
                .foregroundStyle(hovered && enabled ? WorkspaceStyle.onInk : .primary)
                .padding(.horizontal, 13)
                .padding(.vertical, 6.5)
                .background(
                    hovered && enabled ? WorkspaceStyle.ink : WorkspaceStyle.surfaceMuted,
                    in: RoundedRectangle(cornerRadius: 8.5, style: .continuous)
                )
                .overlay {
                    RoundedRectangle(cornerRadius: 8.5, style: .continuous)
                        .strokeBorder(
                            hovered && enabled ? WorkspaceStyle.ink : WorkspaceStyle.lineStrong,
                            lineWidth: 0.75
                        )
                        .allowsHitTesting(false)
                }
        }
        .buttonStyle(.plain)
        .opacity(enabled ? 1 : 0.48)
        .animation(.easeOut(duration: 0.12), value: hovered)
        .onHover { hovered = $0 }
    }
}
