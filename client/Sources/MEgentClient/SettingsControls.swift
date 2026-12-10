import SwiftUI

struct SettingsCardTitle: View {
    let title: String
    let icon: String

    var body: some View {
        HStack(spacing: 10) {
            WorkspaceIcon(symbol: icon, size: 32)
            Text(title)
                .font(.system(size: 14, weight: .semibold))
                .accessibilityAddTraits(.isHeader)
        }
    }
}

struct SettingsInput: View {
    let title: String
    @Binding var text: String
    var prompt: String?
    var secure = false
    @Environment(\.isEnabled) private var enabled
    @FocusState private var focused: Bool

    var body: some View {
        let placeholder = Text(prompt ?? "").foregroundStyle(.secondary)

        VStack(alignment: .leading, spacing: 6) {
            SettingsFieldLabel(title: title)

            Group {
                if secure {
                    SecureField(title, text: $text, prompt: placeholder)
                } else {
                    TextField(title, text: $text, prompt: placeholder)
                }
            }
            .textFieldStyle(.plain)
            .labelsHidden()
            .accessibilityLabel(title)
            .focused($focused)
            .modifier(SettingsFieldSurface(focused: focused))
            .simultaneousGesture(TapGesture().onEnded {
                if enabled { focused = true }
            })
        }
        .frame(maxWidth: .infinity, alignment: .leading)
    }
}

struct SettingsDropdown: View {
    struct Option: Identifiable {
        let id: String
        let title: String
    }

    let title: String
    @Binding var selection: String
    let options: [Option]
    @Environment(\.isEnabled) private var enabled
    @Environment(\.accessibilityReduceMotion) private var reduceMotion
    @FocusState private var focused: Bool
    @UIState private var expanded = false
    @UIState private var fieldWidth: CGFloat = 220

    var body: some View {
        let current = options.first { $0.id == selection }?.title ?? selection
        let available = options.contains { $0.id == selection }
            ? options : [Option(id: selection, title: current)] + options

        VStack(alignment: .leading, spacing: 6) {
            SettingsFieldLabel(title: title)

            Button {
                expanded.toggle()
            } label: {
                HStack(spacing: 8) {
                    Text(current)
                        .lineLimit(1)
                        .frame(maxWidth: .infinity, alignment: .leading)
                    Image(systemName: "chevron.down")
                        .font(.system(size: 10, weight: .semibold))
                        .foregroundStyle(.secondary)
                        .rotationEffect(.degrees(expanded ? 180 : 0))
                        .animation(reduceMotion ? nil : .interpolatingSpring(stiffness: 300, damping: 26), value: expanded)
                        .accessibilityHidden(true)
                }
                .modifier(SettingsFieldSurface(focused: focused || expanded))
            }
            .buttonStyle(.plain)
            .focused($focused)
            .accessibilityLabel(title)
            .accessibilityValue(current)
            .help(current)
            .onGeometryChange(for: CGFloat.self, of: { $0.size.width }) { fieldWidth = $0 }
            .onKeyPress(.downArrow) {
                guard enabled, !expanded else { return .ignored }
                expanded = true
                return .handled
            }
            .popover(isPresented: $expanded, arrowEdge: .bottom) {
                SettingsDropdownOptions(options: available, selection: selection, width: max(fieldWidth, 220)) {
                    selection = $0
                    expanded = false
                    focused = true
                } onDismiss: {
                    expanded = false
                    focused = true
                }
            }
        }
        .frame(maxWidth: .infinity, alignment: .leading)
    }
}

struct SettingsDropdownOptions: View {
    let options: [SettingsDropdown.Option]
    let selection: String
    let width: CGFloat
    let onSelect: (String) -> Void
    let onDismiss: () -> Void
    @UIState private var highlighted: String?
    @FocusState private var listFocused: Bool

    var body: some View {
        ScrollViewReader { scroll in
            ScrollView {
                VStack(spacing: 3) {
                    ForEach(options) { option in
                        Button {
                            onSelect(option.id)
                        } label: {
                            HStack(spacing: 8) {
                                Text(option.title)
                                    .lineLimit(1)
                                Spacer(minLength: 6)
                                if option.id == selection {
                                    Image(systemName: "checkmark")
                                        .font(.system(size: 11, weight: .semibold))
                                        .accessibilityHidden(true)
                                }
                            }
                        }
                        .buttonStyle(SettingsChoiceButtonStyle(selected: option.id == selection,
                                                               highlighted: option.id == highlighted))
                        .accessibilityAddTraits(option.id == selection ? .isSelected : [])
                        .help(option.title)
                        .id(option.id)
                    }
                }
                .padding(6)
            }
            .scrollBounceBehavior(.basedOnSize)
            .frame(width: width, height: CGFloat(min(options.count, 7)) * 41 + 9)
            .background(WorkspaceStyle.surface)
            .focusable()
            .focusEffectDisabled()
            .focused($listFocused)
            .onKeyPress(.upArrow) { move(-1); return .handled }
            .onKeyPress(.downArrow) { move(1); return .handled }
            .onKeyPress(.return) { accept(); return .handled }
            .onKeyPress(.space) { accept(); return .handled }
            .onKeyPress(.escape) { onDismiss(); return .handled }
            .task {
                listFocused = true
                scroll.scrollTo(selection)
            }
            .onChange(of: highlighted) {
                if let highlighted { scroll.scrollTo(highlighted) }
            }
        }
    }

    private func move(_ distance: Int) {
        guard !options.isEmpty else { return }
        let index = options.firstIndex { $0.id == (highlighted ?? selection) } ?? 0
        highlighted = options[min(max(index + distance, 0), options.count - 1)].id
    }

    private func accept() {
        onSelect(highlighted ?? selection)
    }
}

struct SettingsChoiceButtonStyle: ButtonStyle {
    let selected: Bool
    var highlighted = false
    @Environment(\.isEnabled) private var enabled
    @Environment(\.accessibilityReduceMotion) private var reduceMotion
    @UIState private var hovered = false

    func makeBody(configuration: Configuration) -> some View {
        let emphasized = highlighted || hovered && enabled
        let shape = RoundedRectangle(cornerRadius: 9, style: .continuous)

        configuration.label
            .font(.system(size: 13, weight: selected ? .semibold : .medium))
            .foregroundStyle(WorkspaceStyle.ink)
            .padding(.horizontal, 11)
            .frame(maxWidth: .infinity, minHeight: 38, alignment: .leading)
            .background(selected || emphasized || configuration.isPressed ? WorkspaceStyle.surfaceMuted : .clear, in: shape)
            .overlay {
                shape.strokeBorder(highlighted ? WorkspaceStyle.lineStrong : .clear, lineWidth: 1)
                    .allowsHitTesting(false)
            }
            .contentShape(shape)
            .opacity(enabled ? 1 : 0.55)
            .animation(reduceMotion ? nil : .easeOut(duration: 0.12), value: emphasized)
            .onHover { hovered = $0 }
    }
}

private struct SettingsFieldLabel: View {
    let title: String

    var body: some View {
        Text(title)
            .font(.system(size: 11.5, weight: .medium))
            .foregroundStyle(.secondary)
            .accessibilityHidden(true)
    }
}

private struct SettingsFieldSurface: ViewModifier {
    var focused = false
    @Environment(\.isEnabled) private var enabled
    @Environment(\.accessibilityReduceMotion) private var reduceMotion
    @UIState private var hovered = false

    func body(content: Content) -> some View {
        let shape = RoundedRectangle(cornerRadius: 10, style: .continuous)
        let border = focused ? WorkspaceStyle.ink.opacity(0.6)
            : hovered && enabled ? WorkspaceStyle.lineStrong : WorkspaceStyle.line

        content
            .font(.system(size: 13, weight: .medium))
            .padding(.horizontal, 12)
            .frame(maxWidth: .infinity, minHeight: 38, alignment: .leading)
            .foregroundStyle(WorkspaceStyle.ink)
            .background(focused ? WorkspaceStyle.surface : WorkspaceStyle.canvas, in: shape)
            .overlay {
                shape.strokeBorder(border, lineWidth: focused ? 1.5 : 0.75)
                    .allowsHitTesting(false)
            }
            .contentShape(shape)
            .opacity(enabled ? 1 : 0.55)
            .animation(reduceMotion ? nil : .easeOut(duration: 0.15), value: focused)
            .animation(reduceMotion ? nil : .easeOut(duration: 0.15), value: hovered)
            .onHover { hovered = $0 }
    }
}
