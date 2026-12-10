import SwiftUI

// 设置页的"分组列表"零件（2026-11-25）：卡片外的小标题、圆角卡片、一行一项（左名称右控件）、
// 行间细线、底部灰色链接行、浅灰胶囊控件，以及自动保存的状态。

/// 一组设置（或一个自动保存单位）的保存状态。
enum SettingsSaveState: Equatable {
    case saving
    case saved
    case failed(String)
}

/// 小节标题 + 圆角卡片。行之间用 `SettingsDivider()` 隔开；`footer` 是卡片下面的灰色说明。
/// `status` 在标题右边显示"保存中 / 已保存"，出错时在卡片下面显示红字。
struct SettingsGroup<Content: View>: View {
    var title: String?
    var footer: String? = nil
    /// footer 是功能说明（默认）：「显示功能说明」关掉时隐藏；空列表这类提示传 false
    var footerIsHint = true
    var status: SettingsSaveState? = nil
    var trailing: AnyView? = nil
    @ViewBuilder var content: Content
    @Environment(AppModel.self) private var model

    var body: some View {
        VStack(alignment: .leading, spacing: 8) {
            if title != nil || status != nil || trailing != nil {
                HStack(spacing: 8) {
                    if let title {
                        Text(title)
                            .font(.system(size: 14, weight: .semibold))
                            .accessibilityAddTraits(.isHeader)
                    }
                    Spacer(minLength: 6)
                    statusView
                    if let trailing { trailing }
                }
                .padding(.horizontal, 4)
            }

            VStack(spacing: 0) { content }
                .frame(maxWidth: .infinity, alignment: .leading)
                .background(WorkspaceStyle.surface, in: RoundedRectangle(cornerRadius: 14, style: .continuous))
                .overlay {
                    RoundedRectangle(cornerRadius: 14, style: .continuous)
                        .strokeBorder(WorkspaceStyle.line, lineWidth: 0.75)
                        .allowsHitTesting(false)
                }
                .clipShape(RoundedRectangle(cornerRadius: 14, style: .continuous))

            if case .failed(let reason) = status {
                Label(reason, systemImage: "exclamationmark.circle")
                    .font(.system(size: 12))
                    .foregroundStyle(.red)
                    .fixedSize(horizontal: false, vertical: true)
                    .padding(.horizontal, 4)
            }
            if let footer {
                let text = Text(footer)
                    .font(.system(size: 12))
                    .foregroundStyle(.secondary)
                    .fixedSize(horizontal: false, vertical: true)
                    .padding(.horizontal, 4)
                if footerIsHint { text.featureHint() } else { text }
            }
        }
    }

    @ViewBuilder private var statusView: some View {
        switch status {
        case .saving:
            ProgressView().controlSize(.mini)
        case .saved:
            Label(model.t("settings.autosaved"), systemImage: "checkmark")
                .font(.system(size: 11.5, weight: .medium))
                .foregroundStyle(.secondary)
                .transition(.opacity)
        default:
            EmptyView()
        }
    }
}

/// 卡片里两行之间的细线：从内容左边开始，不贯通。
struct SettingsDivider: View {
    var body: some View {
        Rectangle()
            .fill(WorkspaceStyle.line)
            .frame(height: 0.75)
            .padding(.leading, 16)
    }
}

/// 一行：左边名称（下面可带小字），右边控件；`error` 显示在整行下面。
struct SettingsRow<Trailing: View>: View {
    let label: String
    var detail: String? = nil
    var error: String? = nil
    /// detail 是功能说明（不是状态或数据）：「显示功能说明」关掉时隐藏
    var detailIsHint = false
    @ViewBuilder var trailing: Trailing

    var body: some View {
        VStack(alignment: .leading, spacing: 5) {
            HStack(alignment: .center, spacing: 12) {
                VStack(alignment: .leading, spacing: 2) {
                    Text(label)
                        .font(.system(size: 13.5))
                        .lineLimit(2)
                        .fixedSize(horizontal: false, vertical: true)
                    if let detail, !detail.isEmpty {
                        let text = Text(detail)
                            .font(.system(size: 12))
                            .foregroundStyle(.secondary)
                            .fixedSize(horizontal: false, vertical: true)
                        if detailIsHint { text.featureHint() } else { text }
                    }
                }
                .frame(maxWidth: .infinity, alignment: .leading)
                trailing
            }
            if let error, !error.isEmpty {
                Text(error)
                    .font(.system(size: 12))
                    .foregroundStyle(.red)
                    .fixedSize(horizontal: false, vertical: true)
            }
        }
        .padding(.horizontal, 16)
        .padding(.vertical, 9)
        .frame(minHeight: 46)
        .accessibilityElement(children: .contain)
        .accessibilityLabel(label)
    }
}

extension SettingsRow where Trailing == EmptyView {
    init(label: String, detail: String? = nil, error: String? = nil, detailIsHint: Bool = false) {
        self.init(label: label, detail: detail, error: error, detailIsHint: detailIsHint) { EmptyView() }
    }
}

/// 一行"点进去看"：左名称、右边灰字状态和 ›；整行可点（账号列表用）。
struct SettingsNavRow: View {
    let label: String
    var value: String? = nil
    var icon: String? = nil
    let action: () -> Void
    @UIState private var hovered = false

    var body: some View {
        Button(action: action) {
            HStack(spacing: 10) {
                if let icon {
                    Image(systemName: icon)
                        .font(.system(size: 13, weight: .medium))
                        .foregroundStyle(.secondary)
                        .frame(width: 18)
                        .accessibilityHidden(true)
                }
                Text(label)
                    .font(.system(size: 13.5))
                    .lineLimit(1)
                    .truncationMode(.middle)
                Spacer(minLength: 8)
                if let value, !value.isEmpty {
                    Text(value)
                        .font(.system(size: 12.5))
                        .foregroundStyle(.secondary)
                        .lineLimit(1)
                }
                Image(systemName: "chevron.right")
                    .font(.system(size: 11, weight: .semibold))
                    .foregroundStyle(.tertiary)
                    .accessibilityHidden(true)
            }
            .padding(.horizontal, 16)
            .frame(maxWidth: .infinity, minHeight: 46, alignment: .leading)
            .background(hovered ? WorkspaceStyle.surfaceMuted.opacity(0.6) : .clear)
            .contentShape(.rect)
        }
        .buttonStyle(.plain)
        .onHover { hovered = $0 }
        .accessibilityLabel(label)
        .accessibilityValue(value ?? "")
    }
}

/// 卡片里最后一行的灰色链接（"＋ 添加…""恢复默认 ›"）。
struct SettingsLinkRow: View {
    let title: String
    var icon: String? = nil
    var chevron = true
    var role: ButtonRole? = nil
    let action: () -> Void
    @UIState private var hovered = false

    var body: some View {
        Button(role: role, action: action) {
            HStack(spacing: 6) {
                if let icon {
                    Image(systemName: icon)
                        .font(.system(size: 12, weight: .semibold))
                        .accessibilityHidden(true)
                }
                Text(title)
                    .font(.system(size: 13))
                if chevron {
                    Image(systemName: "chevron.right")
                        .font(.system(size: 10.5, weight: .semibold))
                        .accessibilityHidden(true)
                }
                Spacer(minLength: 0)
            }
            .foregroundStyle(role == .destructive ? Color.red : (hovered ? Color.primary : Color.secondary))
            .padding(.horizontal, 16)
            .frame(maxWidth: .infinity, minHeight: 40, alignment: .leading)
            .contentShape(.rect)
        }
        .buttonStyle(.plain)
        .onHover { hovered = $0 }
    }
}

// MARK: - 胶囊控件

/// 浅灰底的圆角胶囊外观（下拉框、输入框、颜色块共用）。
struct PillSurface: ViewModifier {
    var focused = false
    var invalid = false
    @Environment(\.isEnabled) private var enabled
    @UIState private var hovered = false

    func body(content: Content) -> some View {
        let border: Color = invalid ? .red.opacity(0.8)
            : focused ? WorkspaceStyle.ink.opacity(0.55)
            : hovered && enabled ? WorkspaceStyle.lineStrong : .clear
        content
            .font(.system(size: 13))
            .foregroundStyle(WorkspaceStyle.ink)
            .padding(.horizontal, 12)
            .frame(minHeight: 30)
            .background(focused ? WorkspaceStyle.surface : WorkspaceStyle.surfaceMuted, in: Capsule())
            .overlay {
                Capsule().strokeBorder(border, lineWidth: focused || invalid ? 1.25 : 0.75)
                    .allowsHitTesting(false)
            }
            .contentShape(Capsule())
            .opacity(enabled ? 1 : 0.5)
            .onHover { hovered = $0 }
    }
}

/// 胶囊下拉框：当前值 + ⌄；选了就回调（调用方负责保存）。
struct PillDropdown: View {
    let title: String
    @Binding var selection: String
    let options: [SettingsDropdown.Option]
    var width: CGFloat? = nil
    var leading: ((String) -> AnyView)? = nil
    @Environment(\.isEnabled) private var enabled
    @FocusState private var focused: Bool
    @UIState private var expanded = false

    var body: some View {
        let current = options.first { $0.id == selection }?.title ?? selection
        let available = options.contains { $0.id == selection }
            ? options : [SettingsDropdown.Option(id: selection, title: current)] + options
        Button {
            expanded.toggle()
        } label: {
            HStack(spacing: 7) {
                if let leading { leading(selection) }
                Text(current)
                    .lineLimit(1)
                    .frame(maxWidth: width == nil ? nil : .infinity, alignment: .leading)
                Image(systemName: "chevron.down")
                    .font(.system(size: 9.5, weight: .semibold))
                    .foregroundStyle(.secondary)
                    .accessibilityHidden(true)
            }
            .frame(width: width.map { $0 - 24 }, alignment: .leading)
            .modifier(PillSurface(focused: expanded))
        }
        .buttonStyle(.plain)
        .focused($focused)
        .accessibilityLabel(title)
        .accessibilityValue(current)
        .help(current)
        .onKeyPress(.downArrow) {
            guard enabled, !expanded else { return .ignored }
            expanded = true
            return .handled
        }
        .popover(isPresented: $expanded, arrowEdge: .bottom) {
            SettingsDropdownOptions(options: available, selection: selection, width: max(width ?? 200, 200)) {
                selection = $0
                expanded = false
                focused = true
            } onDismiss: {
                expanded = false
                focused = true
            }
        }
    }
}

/// 胶囊输入框：按回车或焦点离开时调 `onCommit`（调用方判断有没有改、负责校验和保存）。
struct PillField: View {
    let title: String
    @Binding var text: String
    var prompt: String? = nil
    var width: CGFloat = 160
    var secure = false
    var invalid = false
    var monospaced = false
    var onCommit: () -> Void = {}
    @FocusState private var focused: Bool

    var body: some View {
        let placeholder = Text(prompt ?? "").foregroundStyle(.tertiary)
        Group {
            if secure {
                SecureField(title, text: $text, prompt: placeholder)
            } else {
                TextField(title, text: $text, prompt: placeholder)
            }
        }
        .textFieldStyle(.plain)
        .labelsHidden()
        .font(monospaced ? .system(size: 13, design: .monospaced) : .system(size: 13))
        .multilineTextAlignment(.leading)
        .accessibilityLabel(title)
        .focused($focused)
        .onSubmit(onCommit)
        .onChange(of: focused) { _, now in if !now { onCommit() } }
        .frame(width: width - 24)
        .modifier(PillSurface(focused: focused, invalid: invalid))
        .onTapGesture { focused = true }
    }
}

/// 账号编辑窗口的外壳：标题、表单、出错提示、删除 / 取消 / 保存。
struct SettingsSheet<Content: View>: View {
    let title: String
    var error: String? = nil
    var saving = false
    var canSave = true
    var width: CGFloat = 480
    var maxHeight: CGFloat = 640
    var onDelete: (() -> Void)? = nil
    let onCancel: () -> Void
    let onSave: () -> Void
    @ViewBuilder var content: Content
    @Environment(AppModel.self) private var model

    var body: some View {
        VStack(alignment: .leading, spacing: 16) {
            Text(title)
                .font(.system(size: 16, weight: .semibold))
                .accessibilityAddTraits(.isHeader)
            ScrollView {
                VStack(alignment: .leading, spacing: 14) { content }
                    .frame(maxWidth: .infinity, alignment: .leading)
            }
            .scrollBounceBehavior(.basedOnSize)
            if let error, !error.isEmpty {
                Label(error, systemImage: "exclamationmark.circle")
                    .font(.system(size: 12))
                    .foregroundStyle(.red)
                    .fixedSize(horizontal: false, vertical: true)
            }
            HStack(spacing: 10) {
                if let onDelete {
                    Button(model.t("settings.remove"), role: .destructive, action: onDelete)
                        .buttonStyle(ToolbarPillButtonStyle())
                }
                Spacer()
                if saving { ProgressView().controlSize(.small) }
                Button(model.t("common.cancel"), action: onCancel)
                    .keyboardShortcut(.cancelAction)
                    .buttonStyle(ToolbarPillButtonStyle())
                Button(model.t("settings.save"), action: onSave)
                    .keyboardShortcut(.defaultAction)
                    .buttonStyle(PrimaryBrandButtonStyle(compact: true))
                    .disabled(!canSave || saving)
            }
        }
        .padding(22)
        .frame(width: width)
        .frame(maxHeight: maxHeight)
    }
}

/// 只看、不需要"保存"的详情窗口（连接器详情等）：标题、可滚动内容、"完成"。
struct SettingsDetailSheet<Content: View>: View {
    let title: String
    @ViewBuilder var content: Content
    @Environment(AppModel.self) private var model
    @Environment(\.dismiss) private var dismiss

    var body: some View {
        VStack(alignment: .leading, spacing: 16) {
            Text(title)
                .font(.system(size: 16, weight: .semibold))
                .accessibilityAddTraits(.isHeader)
            ScrollView {
                content
                    .frame(maxWidth: .infinity, alignment: .leading)
            }
            .scrollBounceBehavior(.basedOnSize)
            HStack {
                Spacer()
                Button(model.t("settings.done")) { dismiss() }
                    .keyboardShortcut(.defaultAction)
                    .buttonStyle(PrimaryBrandButtonStyle(compact: true))
            }
        }
        .padding(22)
        .frame(width: 560)
        .frame(minHeight: 320, maxHeight: 680)
    }
}

/// 扁平分段选择：浅灰长条，选中的一段变白（设置页里切换"连接器 / 技能包 / 插件"这类）。
struct PillSegmented: View {
    @Binding var selection: String
    let options: [(id: String, title: String)]
    @Environment(\.accessibilityReduceMotion) private var reduceMotion
    @Namespace private var thumb

    var body: some View {
        HStack(spacing: 2) {
            ForEach(options, id: \.id) { option in
                let selected = option.id == selection
                Button {
                    withAnimation(reduceMotion ? nil : .easeOut(duration: 0.18)) { selection = option.id }
                } label: {
                    Text(option.title)
                        .font(.system(size: 12.5, weight: selected ? .semibold : .medium))
                        .foregroundStyle(selected ? WorkspaceStyle.ink : Color.secondary)
                        .padding(.horizontal, 14)
                        .frame(minHeight: 26)
                        .background {
                            if selected {
                                Capsule()
                                    .fill(WorkspaceStyle.surface)
                                    .shadow(color: WorkspaceStyle.shadow, radius: 2, x: 0, y: 1)
                                    .matchedGeometryEffect(id: "thumb", in: thumb)
                            }
                        }
                        .contentShape(Capsule())
                }
                .buttonStyle(.plain)
                .accessibilityAddTraits(selected ? .isSelected : [])
            }
        }
        .padding(3)
        .background(WorkspaceStyle.surfaceMuted, in: Capsule())
    }
}
