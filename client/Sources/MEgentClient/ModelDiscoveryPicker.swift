import MEgentCore
import SwiftUI

private struct ModelCapTipID: Hashable {
    let modelId: String
    let capability: ModelCapability
}

private struct ModelCapTipPreference: PreferenceKey {
    struct Entry {
        let id: ModelCapTipID
        let title: String
        let bounds: Anchor<CGRect>
    }

    static let defaultValue: [ModelCapTipID: Entry] = [:]

    static func reduce(value: inout [ModelCapTipID: Entry], nextValue: () -> [ModelCapTipID: Entry]) {
        value.merge(nextValue(), uniquingKeysWith: { _, latest in latest })
    }
}

private extension ModelCapability {
    var tint: Color {
        switch self {
        case .thinking: .purple
        case .tools: .blue
        case .vision: .teal
        case .pdf: .orange
        case .audio: .pink
        case .webSearch: .cyan
        }
    }
}

/// 单个模型能力的小图标：悬停时上浮微放大，并通过 ModelCapTipPreference 在外层显示无裁切的功能名气泡。
private struct ModelCapabilityBadge: View {
    let modelId: String
    let capability: ModelCapability
    let title: String
    @Binding var hoveredTip: ModelCapTipID?
    @Environment(\.accessibilityReduceMotion) private var reduceMotion

    private var tipID: ModelCapTipID { ModelCapTipID(modelId: modelId, capability: capability) }
    private var isHovered: Bool { hoveredTip == tipID }

    var body: some View {
        let tint = capability.tint
        let shape = RoundedRectangle(cornerRadius: 6, style: .continuous)

        Image(systemName: capability.sfSymbol)
            .font(.system(size: 10.5, weight: .semibold))
            .foregroundStyle(tint)
            .frame(width: 22, height: 22)
            .background(tint.opacity(isHovered ? 0.22 : 0.11), in: shape)
            .overlay {
                shape.strokeBorder(tint.opacity(isHovered ? 0.55 : 0.22), lineWidth: 0.75)
                    .allowsHitTesting(false)
            }
            .scaleEffect(isHovered && !reduceMotion ? 1.08 : 1.0)
            .animation(reduceMotion ? nil : .easeOut(duration: 0.14), value: isHovered)
            .contentShape(shape)
            .anchorPreference(key: ModelCapTipPreference.self, value: .bounds) { bounds in
                isHovered ? [tipID: .init(id: tipID, title: title, bounds: bounds)] : [:]
            }
            .onHover { inside in
                if inside {
                    hoveredTip = tipID
                } else if hoveredTip == tipID {
                    hoveredTip = nil
                }
            }
            .onDisappear {
                if hoveredTip == tipID { hoveredTip = nil }
            }
            .help(title)
            .accessibilityLabel(title)
    }
}

/// 供应商弹窗里的"常用模型 + 自动探测可用模型"区块。
struct ModelDiscoverySection: View {
    @Binding var modelsText: String
    let discovered: [DiscoveredModel]
    let discovering: Bool
    let error: String?
    let canDiscover: Bool
    let onDiscover: () -> Void

    @Environment(AppModel.self) private var model
    @Environment(\.accessibilityReduceMotion) private var reduceMotion
    @FocusState private var textFocused: Bool
    @UIState private var filterText = ""
    @UIState private var hoveredTip: ModelCapTipID?

    private var selectedList: [String] {
        SettingsView.modelNames(modelsText)
    }

    private var selectedSet: Set<String> {
        Set(selectedList)
    }

    private var filteredModels: [DiscoveredModel] {
        let q = filterText.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        guard !q.isEmpty else { return discovered }
        return discovered.filter { item in
            item.id.lowercased().contains(q)
                || (item.displayName?.lowercased().contains(q) == true)
        }
    }

    var body: some View {
        let selected = selectedSet
        let count = selectedList.count
        let textShape = RoundedRectangle(cornerRadius: 10, style: .continuous)

        VStack(alignment: .leading, spacing: 8) {
            // 标题行：常用模型 + 已选数 + 探测按钮
            HStack(spacing: 8) {
                Text(model.t("settings.common_models"))
                    .font(.system(size: 11.5, weight: .medium))
                    .foregroundStyle(.secondary)
                if count > 0 {
                    Text(String(format: model.t("settings.models_selected_count"), count, 20))
                        .font(.system(size: 10.5, weight: .medium).monospacedDigit())
                        .foregroundStyle(.secondary)
                        .padding(.horizontal, 7)
                        .padding(.vertical, 2)
                        .background(WorkspaceStyle.surfaceMuted, in: Capsule())
                }
                Spacer(minLength: 6)
                Button(action: onDiscover) {
                    HStack(spacing: 5) {
                        if discovering {
                            ProgressView()
                                .controlSize(.mini)
                                .scaleEffect(0.75)
                                .frame(width: 12, height: 12)
                        } else {
                            Image(systemName: discovered.isEmpty ? "sparkle.magnifyingglass" : "arrow.clockwise")
                                .font(.system(size: 10.5, weight: .semibold))
                        }
                        Text(model.t(discovering ? "settings.models_discovering_short"
                                     : (discovered.isEmpty ? "settings.models_discover" : "settings.models_rediscover")))
                            .font(.system(size: 11.5, weight: .medium))
                    }
                    .foregroundStyle(canDiscover && !discovering ? WorkspaceStyle.ink : Color.secondary)
                    .padding(.horizontal, 10)
                    .frame(height: 24)
                    .background(WorkspaceStyle.surfaceMuted, in: Capsule())
                    .overlay {
                        Capsule().strokeBorder(WorkspaceStyle.line, lineWidth: 0.75)
                            .allowsHitTesting(false)
                    }
                }
                .buttonStyle(.plain)
                .disabled(!canDiscover || discovering)
                .help(model.t(canDiscover ? "settings.models_discover_tip" : "settings.models_discover_need_creds"))
            }

            // 手动输入（与下方探测列表双向同步）
            let placeholder = Text(model.t("settings.common_models_hint")).foregroundStyle(.secondary)
            TextField(model.t("settings.common_models"), text: $modelsText, prompt: placeholder)
                .textFieldStyle(.plain)
                .labelsHidden()
                .font(.system(size: 13, weight: .medium))
                .padding(.horizontal, 12)
                .frame(maxWidth: .infinity, minHeight: 38, alignment: .leading)
                .foregroundStyle(WorkspaceStyle.ink)
                .background(textFocused ? WorkspaceStyle.surface : WorkspaceStyle.canvas, in: textShape)
                .overlay {
                    textShape.strokeBorder(textFocused ? WorkspaceStyle.ink.opacity(0.6) : WorkspaceStyle.line,
                                           lineWidth: textFocused ? 1.5 : 0.75)
                        .allowsHitTesting(false)
                }
                .focused($textFocused)
                .accessibilityLabel(model.t("settings.common_models"))

            // 探测结果区
            if discovering && discovered.isEmpty {
                discoveryStatusRow {
                    ProgressView().controlSize(.small)
                    Text(model.t("settings.models_discovering"))
                        .font(.system(size: 12))
                        .foregroundStyle(.secondary)
                }
            } else if let error, !error.isEmpty, discovered.isEmpty {
                discoveryStatusRow {
                    Image(systemName: "exclamationmark.triangle")
                        .font(.system(size: 12))
                        .foregroundStyle(.orange)
                    Text(error)
                        .font(.system(size: 12))
                        .foregroundStyle(.secondary)
                        .fixedSize(horizontal: false, vertical: true)
                    Spacer(minLength: 4)
                    if canDiscover {
                        Button(model.t("import.retry"), action: onDiscover)
                            .buttonStyle(.plain)
                            .font(.system(size: 11.5, weight: .medium))
                            .foregroundStyle(WorkspaceStyle.ink)
                    }
                }
            } else if !discovered.isEmpty {
                discoveredListCard(selected: selected, selectedCount: count)
            }
        }
        // 气泡渲染在 ScrollView 外层，不会在第一行被顶部裁切
        .overlayPreferenceValue(ModelCapTipPreference.self) { entries in
            GeometryReader { geo in
                if let hoveredTip, let entry = entries[hoveredTip] {
                    let rect = geo[entry.bounds]
                    let clampedX = min(max(44, rect.midX), max(44, geo.size.width - 44))
                    let showBelow = rect.minY < 32
                    let tipY = showBelow ? rect.maxY + 16 : rect.minY - 16
                    VStack(spacing: 0) {
                        if showBelow {
                            TooltipTriangle(pointingUp: true)
                                .fill(WorkspaceStyle.ink)
                                .frame(width: 8, height: 4)
                        }
                        Text(entry.title)
                            .font(.system(size: 11, weight: .medium))
                            .foregroundStyle(WorkspaceStyle.onInk)
                            .padding(.horizontal, 8)
                            .padding(.vertical, 4)
                            .background(WorkspaceStyle.ink, in: RoundedRectangle(cornerRadius: 6, style: .continuous))
                            .shadow(color: Color.black.opacity(0.16), radius: 4, x: 0, y: 2)
                        if !showBelow {
                            TooltipTriangle(pointingUp: false)
                                .fill(WorkspaceStyle.ink)
                                .frame(width: 8, height: 4)
                        }
                    }
                    .fixedSize()
                    .position(x: clampedX, y: tipY)
                    .transition(.opacity.combined(with: .scale(scale: 0.92)))
                    .animation(reduceMotion ? nil : .easeOut(duration: 0.12), value: hoveredTip)
                }
            }
            .allowsHitTesting(false)
        }
        .onChange(of: discovered) { _, newValue in
            if newValue.isEmpty { filterText = "" }
            hoveredTip = nil
        }
    }

    private func discoveryStatusRow<Content: View>(@ViewBuilder content: () -> Content) -> some View {
        let shape = RoundedRectangle(cornerRadius: 10, style: .continuous)
        return HStack(spacing: 8) {
            content()
            Spacer(minLength: 0)
        }
        .padding(.horizontal, 12)
        .padding(.vertical, 10)
        .background(WorkspaceStyle.canvas, in: shape)
        .overlay {
            shape.strokeBorder(WorkspaceStyle.line, lineWidth: 0.75)
                .allowsHitTesting(false)
        }
    }

    private func discoveredListCard(selected: Set<String>, selectedCount: Int) -> some View {
        let shape = RoundedRectangle(cornerRadius: 10, style: .continuous)
        let rows = filteredModels
        return VStack(alignment: .leading, spacing: 0) {
            // 面板顶栏：数量 + 搜索框
            HStack(spacing: 8) {
                Text(String(format: model.t("settings.models_discovered_count"), discovered.count))
                    .font(.system(size: 11, weight: .medium))
                    .foregroundStyle(.secondary)
                    .lineLimit(1)
                if let error, !error.isEmpty {
                    Text("· \(error)")
                        .font(.system(size: 11))
                        .foregroundStyle(.orange)
                        .lineLimit(1)
                }
                Spacer(minLength: 6)
                if discovered.count > 6 {
                    HStack(spacing: 5) {
                        Image(systemName: "magnifyingglass")
                            .font(.system(size: 10))
                            .foregroundStyle(.tertiary)
                        TextField(model.t("settings.models_filter_hint"), text: $filterText)
                            .textFieldStyle(.plain)
                            .font(.system(size: 11.5))
                            .frame(width: 120)
                        if !filterText.isEmpty {
                            Button { filterText = "" } label: {
                                Image(systemName: "xmark.circle.fill")
                                    .font(.system(size: 10))
                                    .foregroundStyle(.tertiary)
                            }
                            .buttonStyle(.plain)
                        }
                    }
                    .padding(.horizontal, 7)
                    .padding(.vertical, 3)
                    .background(WorkspaceStyle.surface, in: Capsule())
                    .overlay {
                        Capsule().strokeBorder(WorkspaceStyle.line, lineWidth: 0.75)
                            .allowsHitTesting(false)
                    }
                }
            }
            .padding(.horizontal, 10)
            .padding(.vertical, 7)

            Rectangle()
                .fill(WorkspaceStyle.line)
                .frame(height: 0.75)

            if rows.isEmpty {
                Text(model.t("settings.models_filter_empty"))
                    .font(.system(size: 12))
                    .foregroundStyle(.secondary)
                    .frame(maxWidth: .infinity, alignment: .center)
                    .padding(.vertical, 16)
            } else {
                ScrollView {
                    LazyVStack(spacing: 2) {
                        ForEach(rows) { item in
                            DiscoveredModelRow(
                                item: item,
                                selected: selected.contains(item.id),
                                disabledAdd: selectedCount >= 20 && !selected.contains(item.id),
                                hoveredTip: $hoveredTip,
                                onToggle: {
                                    modelsText = ModelDiscoveryResult.toggling(item.id, in: modelsText)
                                }
                            )
                        }
                    }
                    .padding(6)
                }
                .scrollBounceBehavior(.basedOnSize)
                .frame(maxHeight: 205)
            }
        }
        .background(WorkspaceStyle.canvas, in: shape)
        .overlay {
            shape.strokeBorder(WorkspaceStyle.line, lineWidth: 0.75)
                .allowsHitTesting(false)
        }
    }
}

private struct DiscoveredModelRow: View {
    let item: DiscoveredModel
    let selected: Bool
    let disabledAdd: Bool
    @Binding var hoveredTip: ModelCapTipID?
    let onToggle: () -> Void

    @Environment(AppModel.self) private var model
    @UIState private var rowHovered = false

    var body: some View {
        let shape = RoundedRectangle(cornerRadius: 7, style: .continuous)
        HStack(spacing: 8) {
            Button(action: onToggle) {
                HStack(spacing: 7) {
                    Image(systemName: selected ? "checkmark.circle.fill" : "circle")
                        .font(.system(size: 13.5, weight: .medium))
                        .foregroundStyle(selected ? WorkspaceStyle.ink : Color.secondary.opacity(0.6))
                        .accessibilityHidden(true)

                    VStack(alignment: .leading, spacing: 1) {
                        HStack(spacing: 6) {
                            Text(item.id)
                                .font(.system(size: 12, weight: selected ? .semibold : .medium, design: .monospaced))
                                .foregroundStyle(WorkspaceStyle.ink)
                                .lineLimit(1)
                                .truncationMode(.middle)
                            if let ctx = item.contextBadge {
                                Text(ctx)
                                    .font(.system(size: 10, weight: .medium).monospacedDigit())
                                    .foregroundStyle(.secondary)
                                    .padding(.horizontal, 5)
                                    .padding(.vertical, 1)
                                    .background(WorkspaceStyle.surfaceMuted, in: Capsule())
                            }
                        }
                        if let name = item.displayName {
                            Text(name)
                                .font(.system(size: 10.5))
                                .foregroundStyle(.secondary)
                                .lineLimit(1)
                        }
                    }
                    Spacer(minLength: 4)
                }
                .contentShape(.rect)
            }
            .buttonStyle(.plain)
            .disabled(disabledAdd)
            .opacity(disabledAdd ? 0.5 : 1)
            .accessibilityLabel(item.id)
            .accessibilityAddTraits(selected ? .isSelected : [])

            if !item.capabilities.isEmpty {
                HStack(spacing: 4) {
                    ForEach(item.capabilities) { cap in
                        ModelCapabilityBadge(
                            modelId: item.id,
                            capability: cap,
                            title: model.t(cap.titleKey),
                            hoveredTip: $hoveredTip
                        )
                    }
                }
            }
        }
        .padding(.horizontal, 8)
        .padding(.vertical, 5)
        .background(selected ? WorkspaceStyle.surface : (rowHovered ? WorkspaceStyle.surfaceMuted.opacity(0.65) : .clear),
                    in: shape)
        .overlay {
            if selected {
                shape.strokeBorder(WorkspaceStyle.lineStrong.opacity(0.75), lineWidth: 0.75)
                    .allowsHitTesting(false)
            }
        }
        .onHover { rowHovered = $0 }
    }
}

private struct TooltipTriangle: Shape {
    let pointingUp: Bool

    func path(in rect: CGRect) -> Path {
        var p = Path()
        if pointingUp {
            p.move(to: CGPoint(x: rect.midX, y: rect.minY))
            p.addLine(to: CGPoint(x: rect.maxX, y: rect.maxY))
            p.addLine(to: CGPoint(x: rect.minX, y: rect.maxY))
        } else {
            p.move(to: CGPoint(x: rect.minX, y: rect.minY))
            p.addLine(to: CGPoint(x: rect.maxX, y: rect.minY))
            p.addLine(to: CGPoint(x: rect.midX, y: rect.maxY))
        }
        p.closeSubpath()
        return p
    }
}

/// 「模型用途」里可输入也可下拉选择的模型选择器：合并供应商常用模型 + 探测到的可用模型及能力小图标。
struct SlotModelPicker: View {
    let title: String
    @Binding var text: String
    let prompt: String
    let width: CGFloat
    let providerSelected: Bool
    let commonModels: [String]
    let discovered: [DiscoveredModel]
    let discovering: Bool
    let error: String?
    let onCommit: () -> Void
    let onDiscover: () -> Void

    @Environment(AppModel.self) private var model
    @Environment(\.accessibilityReduceMotion) private var reduceMotion
    @FocusState private var focused: Bool
    @UIState private var expanded = false
    @UIState private var filterText = ""
    @UIState private var hoveredTip: ModelCapTipID?

    private var mergedItems: [DiscoveredModel] {
        let discoveredMap = Dictionary(uniqueKeysWithValues: discovered.map { ($0.id, $0) })
        var seen = Set<String>()
        var out: [DiscoveredModel] = []
        for id in commonModels where seen.insert(id).inserted {
            out.append(discoveredMap[id] ?? DiscoveredModel(id: id))
        }
        for item in discovered where seen.insert(item.id).inserted {
            out.append(item)
        }
        return out
    }

    private var filteredItems: [DiscoveredModel] {
        let q = filterText.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        guard !q.isEmpty else { return mergedItems }
        return mergedItems.filter {
            $0.id.lowercased().contains(q) || ($0.displayName?.lowercased().contains(q) == true)
        }
    }

    var body: some View {
        let placeholder = Text(prompt).foregroundStyle(.tertiary)
        HStack(spacing: 4) {
            TextField(title, text: $text, prompt: placeholder)
                .textFieldStyle(.plain)
                .labelsHidden()
                .font(.system(size: 13))
                .multilineTextAlignment(.leading)
                .accessibilityLabel(title)
                .focused($focused)
                .onSubmit(onCommit)
                .onChange(of: focused) { _, now in if !now { onCommit() } }
            if providerSelected {
                Button {
                    expanded.toggle()
                    if expanded && discovered.isEmpty && !discovering {
                        onDiscover()
                    }
                } label: {
                    Image(systemName: "chevron.down")
                        .font(.system(size: 9.5, weight: .semibold))
                        .foregroundStyle(.secondary)
                        .rotationEffect(.degrees(expanded ? 180 : 0))
                        .animation(reduceMotion ? nil : .easeOut(duration: 0.15), value: expanded)
                        .frame(width: 20, height: 22)
                        .contentShape(.rect)
                }
                .buttonStyle(.plain)
                .help(model.t("settings.models_discover_tip"))
            }
        }
        .frame(width: width - 24, alignment: .leading)
        .modifier(PillSurface(focused: focused || expanded))
        .onKeyPress(.downArrow) {
            guard providerSelected, !expanded else { return .ignored }
            expanded = true
            if discovered.isEmpty && !discovering { onDiscover() }
            return .handled
        }
        .popover(isPresented: $expanded, arrowEdge: .bottom) {
            popoverBody
        }
    }

    private var popoverBody: some View {
        let items = filteredItems
        let current = text.trimmingCharacters(in: .whitespacesAndNewlines)
        return VStack(alignment: .leading, spacing: 0) {
            HStack(spacing: 8) {
                if mergedItems.count > 6 {
                    HStack(spacing: 5) {
                        Image(systemName: "magnifyingglass")
                            .font(.system(size: 10.5))
                            .foregroundStyle(.tertiary)
                        TextField(model.t("settings.models_filter_hint"), text: $filterText)
                            .textFieldStyle(.plain)
                            .font(.system(size: 12))
                        if !filterText.isEmpty {
                            Button { filterText = "" } label: {
                                Image(systemName: "xmark.circle.fill")
                                    .font(.system(size: 10.5))
                                    .foregroundStyle(.tertiary)
                            }
                            .buttonStyle(.plain)
                        }
                    }
                    .padding(.horizontal, 8)
                    .padding(.vertical, 4)
                    .background(WorkspaceStyle.canvas, in: Capsule())
                    .overlay {
                        Capsule().strokeBorder(WorkspaceStyle.line, lineWidth: 0.75)
                            .allowsHitTesting(false)
                    }
                } else {
                    Text(model.t("settings.model_name"))
                        .font(.system(size: 11.5, weight: .medium))
                        .foregroundStyle(.secondary)
                    Spacer(minLength: 4)
                }

                Button(action: onDiscover) {
                    if discovering {
                        ProgressView().controlSize(.mini).scaleEffect(0.75).frame(width: 14, height: 14)
                    } else {
                        Image(systemName: "arrow.clockwise")
                            .font(.system(size: 11, weight: .semibold))
                            .foregroundStyle(.secondary)
                    }
                }
                .buttonStyle(.plain)
                .disabled(discovering)
                .help(model.t("settings.models_rediscover"))
            }
            .padding(.horizontal, 10)
            .padding(.vertical, 8)

            Rectangle().fill(WorkspaceStyle.line).frame(height: 0.75)

            if discovering && items.isEmpty {
                HStack(spacing: 8) {
                    ProgressView().controlSize(.small)
                    Text(model.t("settings.models_discovering"))
                        .font(.system(size: 12))
                        .foregroundStyle(.secondary)
                }
                .padding(14)
            } else if items.isEmpty {
                VStack(alignment: .leading, spacing: 6) {
                    Text(error ?? model.t(mergedItems.isEmpty ? "settings.models_discover_empty" : "settings.models_filter_empty"))
                        .font(.system(size: 12))
                        .foregroundStyle(.secondary)
                        .fixedSize(horizontal: false, vertical: true)
                }
                .padding(14)
            } else {
                ScrollView {
                    LazyVStack(spacing: 2) {
                        ForEach(items) { item in
                            let selected = item.id == current
                            HStack(spacing: 8) {
                                Button {
                                    text = item.id
                                    expanded = false
                                    filterText = ""
                                    onCommit()
                                } label: {
                                    HStack(spacing: 6) {
                                        Image(systemName: selected ? "checkmark" : "")
                                            .font(.system(size: 10.5, weight: .semibold))
                                            .frame(width: 12)
                                        Text(item.id)
                                            .font(.system(size: 12, weight: selected ? .semibold : .medium, design: .monospaced))
                                            .foregroundStyle(WorkspaceStyle.ink)
                                            .lineLimit(1)
                                            .truncationMode(.middle)
                                        if let ctx = item.contextBadge {
                                            Text(ctx)
                                                .font(.system(size: 10, weight: .medium).monospacedDigit())
                                                .foregroundStyle(.secondary)
                                                .padding(.horizontal, 5)
                                                .padding(.vertical, 1)
                                                .background(WorkspaceStyle.surfaceMuted, in: Capsule())
                                        }
                                        Spacer(minLength: 4)
                                    }
                                    .contentShape(.rect)
                                }
                                .buttonStyle(.plain)

                                if !item.capabilities.isEmpty {
                                    HStack(spacing: 4) {
                                        ForEach(item.capabilities) { cap in
                                            ModelCapabilityBadge(
                                                modelId: item.id,
                                                capability: cap,
                                                title: model.t(cap.titleKey),
                                                hoveredTip: $hoveredTip
                                            )
                                        }
                                    }
                                }
                            }
                            .padding(.horizontal, 8)
                            .padding(.vertical, 6)
                            .background(selected ? WorkspaceStyle.surfaceMuted : .clear,
                                        in: RoundedRectangle(cornerRadius: 7, style: .continuous))
                        }
                    }
                    .padding(6)
                }
                .scrollBounceBehavior(.basedOnSize)
                .frame(maxHeight: 260)
            }
        }
        .frame(width: 360)
        .background(WorkspaceStyle.surface)
        .overlayPreferenceValue(ModelCapTipPreference.self) { entries in
            GeometryReader { geo in
                if let hoveredTip, let entry = entries[hoveredTip] {
                    let rect = geo[entry.bounds]
                    let clampedX = min(max(44, rect.midX), max(44, geo.size.width - 44))
                    let showBelow = rect.minY < 32
                    let tipY = showBelow ? rect.maxY + 16 : rect.minY - 16
                    VStack(spacing: 0) {
                        if showBelow {
                            TooltipTriangle(pointingUp: true)
                                .fill(WorkspaceStyle.ink)
                                .frame(width: 8, height: 4)
                        }
                        Text(entry.title)
                            .font(.system(size: 11, weight: .medium))
                            .foregroundStyle(WorkspaceStyle.onInk)
                            .padding(.horizontal, 8)
                            .padding(.vertical, 4)
                            .background(WorkspaceStyle.ink, in: RoundedRectangle(cornerRadius: 6, style: .continuous))
                            .shadow(color: Color.black.opacity(0.16), radius: 4, x: 0, y: 2)
                        if !showBelow {
                            TooltipTriangle(pointingUp: false)
                                .fill(WorkspaceStyle.ink)
                                .frame(width: 8, height: 4)
                        }
                    }
                    .fixedSize()
                    .position(x: clampedX, y: tipY)
                    .transition(.opacity.combined(with: .scale(scale: 0.92)))
                    .animation(reduceMotion ? nil : .easeOut(duration: 0.12), value: hoveredTip)
                }
            }
            .allowsHitTesting(false)
        }
        .onDisappear { hoveredTip = nil }
    }
}
