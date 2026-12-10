import MEgentCore
import SwiftUI

struct Sidebar: View {
    @Environment(AppModel.self) private var model
    @Environment(\.accessibilityReduceMotion) private var reduceMotion
    @AppStorage("workspace.sidebarPinned") private var pinned = false
    @AppStorage("workspace.sidebarConversationsExpanded") private var conversationsExpanded = false
    let destination: WorkspaceDestination
    let onSelect: (WorkspaceDestination) -> Void
    let onStop: () -> Void
    let runningAction: String?
    let stopping: Bool
    let justStopped: Bool
    @UIState private var hovered: SidebarTipID?
    /// Batch delete: picking conversations instead of opening them.
    @UIState private var picking = false
    @UIState private var picked: Set<String> = []
    @UIState private var hoveredRow: String?
    @UIState private var pendingDelete: [ConvRow] = []
    @UIState private var deleteError: String?

    private var glass: Bool { WorkspaceThemeStore.shared.glass }

    var body: some View {
        let sections = sidebarSections(model.conversations).filter { $0.0 != .general }
        VStack(alignment: .leading, spacing: 12) {
            brand.padding(.top, 44)
            VStack(spacing: 2) {
                pinButton
                nav(model.t("conv.general"), icon: "house", target: .conversation("general"), shortcut: "⌘1")
                    .keyboardShortcut("1", modifiers: .command)
                nav(model.t("copyme.page.title"), icon: "person.2", target: .copyMe)
                fastToggle
            }
            conversationsPanel(sections)
            if !conversationsExpanded || sections.isEmpty { Spacer(minLength: 0) }
            Divider()
            VStack(spacing: 2) {
                nav(model.t("notes.page.title"), icon: "lightbulb", target: .notes)
                nav(model.t("ledger.page.title"), icon: "clock.arrow.circlepath", target: .ledger)
                nav(model.t("schedules.page.title"), icon: "alarm", target: .schedules)
                nav(model.t("home.settings"), icon: "gearshape", target: .settings, shortcut: "⌘,")
                    .keyboardShortcut(",", modifiers: .command)
                let stopTitle = model.t(stopping ? "settings.stopping" : (justStopped ? "settings.stopped_all" : "settings.stop_all"))
                Button(role: justStopped ? nil : .destructive, action: onStop) {
                    Group {
                        if stopping {
                            HStack(spacing: 9) {
                                ProgressView().controlSize(.mini).frame(width: 16)
                                if pinned { Text(stopTitle).lineLimit(1) }
                            }
                        } else if justStopped {
                            rowLabel(stopTitle, icon: "checkmark.circle.fill")
                                .foregroundStyle(.green)
                        } else {
                            rowLabel(stopTitle, icon: "stop.circle")
                        }
                    }
                    .modifier(SidebarRowLayout(pinned: pinned))
                }
                .buttonStyle(SidebarMorphButtonStyle())
                .disabled(!model.connected || model.versionMismatch || stopping)
                .accessibilityLabel(stopTitle)
                .modifier(tip(.stop, title: stopTitle))
            }
            let connected = model.connected && !model.snapshotFailed
            let status = model.t(connected ? "workspace.connected" : "workspace.disconnected")
            rowLabel(status, icon: connected ? "circle.fill" : "circle")
                .font(.caption)
                .foregroundStyle(.secondary)
                .frame(maxWidth: .infinity, alignment: pinned ? .leading : .center)
                .padding(.horizontal, pinned ? 9 : 0)
                .padding(.bottom, 3)
                .accessibilityLabel(status)
        }
        .padding(.horizontal, pinned ? 12 : (glass ? 16 : 6))
        .padding(.bottom, 11)
        .alert(deleteTitle, isPresented: Binding(get: { !pendingDelete.isEmpty }, set: { if !$0 { pendingDelete = [] } })) {
            Button(model.t("conv.delete"), role: .destructive) {
                let rows = pendingDelete
                pendingDelete = []
                runDelete(rows)
            }
            Button(model.t("common.cancel"), role: .cancel) {}
        } message: {
            Text(deleteMessage)
        }
        .alert(deleteError ?? "", isPresented: Binding(get: { deleteError != nil }, set: { if !$0 { deleteError = nil } })) {
            Button(model.t("settings.done"), role: .cancel) {}
        }
        // 玻璃样式下侧栏是一块独立面板，红黄绿三个按钮在它里面：收起时也要放得下（约 70pt）
        .frame(width: pinned ? 196 : (glass ? 70 : 50))
        .frame(maxHeight: .infinity, alignment: .top)
        .background {
            ZStack(alignment: .top) {
                WorkspaceStyle.sidebar
                WindowDragArea().frame(height: 42)
            }
        }
        .overlayPreferenceValue(SidebarTipPreference.self) { entries in
            if !pinned {
                GeometryReader { geometry in
                    let target = hovered.flatMap { entries[$0] }.map {
                        SidebarTipTarget(label: $0.label, row: geometry[$0.bounds])
                    }
                    SidebarMorphTooltip(target: target, viewport: geometry.size)
                }
                .allowsHitTesting(false)
                .accessibilityHidden(true)
            }
        }
    }

    private var brand: some View {
        HStack(spacing: 10) {
            MEgentLogo(size: pinned ? 32 : 26, state: model.motionState(runningAction: runningAction))
                .shadow(color: WorkspaceStyle.shadow, radius: 5, x: 0, y: 2)
            if pinned {
                VStack(alignment: .leading, spacing: 1) {
                    Text("MEgent").font(.system(size: 15, weight: .bold))
                    Text(model.t("workspace.tagline")).font(.caption).foregroundStyle(.secondary)
                }
            }
        }
        .padding(.horizontal, pinned ? 6 : 0)
        .frame(maxWidth: .infinity, alignment: pinned ? .leading : .center)
    }

    private var pinButton: some View {
        let title = model.t(pinned ? "workspace.sidebar.unpin" : "workspace.sidebar.pin")
        return Button {
            withAnimation(reduceMotion ? nil : .interpolatingSpring(stiffness: 260, damping: 24)) {
                pinned.toggle()
            }
        } label: {
            rowLabel(title, icon: "sidebar.left")
                .modifier(SidebarRowLayout(pinned: pinned))
        }
        .buttonStyle(SidebarMorphButtonStyle())
        .accessibilityLabel(title)
        .accessibilityAddTraits(pinned ? .isSelected : [])
        .modifier(tip(.pin, title: title))
    }

    private func conversationsPanel(_ sections: [(SidebarSection, [ConvRow])]) -> some View {
        let title = model.t("conv.sidebar.title")
        let action = model.t(conversationsExpanded ? "conv.sidebar.collapse" : "conv.sidebar.expand")
        return VStack(alignment: .leading, spacing: 0) {
            if !pinned { newConversationButton }
            HStack(spacing: 2) {
            Button {
                withAnimation(reduceMotion ? nil : .easeInOut(duration: 0.22)) {
                    conversationsExpanded.toggle()
                }
            } label: {
                HStack(spacing: 6) {
                    rowLabel(title, icon: conversationsExpanded && !pinned ? "bubble.left.and.bubble.right.fill" : "bubble.left.and.bubble.right")
                    if pinned {
                        Spacer(minLength: 0)
                        Image(systemName: "chevron.right")
                            .font(.system(size: 9, weight: .semibold))
                            .rotationEffect(.degrees(conversationsExpanded ? 90 : 0))
                    }
                }
                .font(.system(size: 13, weight: .semibold))
                .modifier(SidebarRowLayout(pinned: pinned))
            }
            .buttonStyle(SidebarMorphButtonStyle())
            .accessibilityLabel(action)
            .modifier(tip(.conversations, title: title))
                if pinned {
                    if conversationsExpanded && !sections.isEmpty {
                        headerIcon(picking ? "xmark" : "checklist",
                                   label: model.t(picking ? "conv.pick.cancel" : "conv.pick.start")) {
                            picking.toggle()
                            picked = []
                        }
                    }
                    newConversationButton
                }
            }

            if conversationsExpanded {
                Divider()
                if sections.isEmpty {
                    rowLabel(model.t("conv.sidebar.empty"), icon: "tray")
                        .font(.caption)
                        .foregroundStyle(.secondary)
                        .frame(maxWidth: .infinity)
                        .padding(.vertical, 8)
                        .accessibilityLabel(model.t("conv.sidebar.empty"))
                } else {
                    ScrollView {
                        LazyVStack(alignment: .leading, spacing: 3) {
                            ForEach(sections, id: \.0) { section, rows in
                                if pinned {
                                    Text(sectionTitle(section, count: rows.count))
                                        .font(.system(size: 11, weight: .semibold))
                                        .foregroundStyle(.secondary)
                                        .padding(.horizontal, 10)
                                        .padding(.vertical, 4)
                                        .accessibilityAddTraits(.isHeader)
                                }
                                ForEach(rows) { row in conversation(row) }
                                if !pinned && section != sections.last?.0 {
                                    Divider().padding(.horizontal, 7)
                                }
                            }
                        }
                        .padding(3)
                    }
                    if picking && pinned { pickBar(sections) }
                }
            }
        }
        .background(WorkspaceStyle.surface.opacity(0.5), in: RoundedRectangle(cornerRadius: 9))
        .overlay {
            RoundedRectangle(cornerRadius: 9)
                .strokeBorder(WorkspaceStyle.line, lineWidth: 0.75)
                .allowsHitTesting(false)
        }
    }

    private func sectionTitle(_ section: SidebarSection, count: Int) -> String {
        switch section {
        case .needsYou: String(format: model.t("conv.section.needs_you"), count)
        case .active: model.t("conv.section.active")
        case .ended: model.t("conv.section.ended")
        case .general: model.t("conv.general")
        }
    }

    /// Main chat and "Copy me" stay; a schedule can go only after it no longer runs (ended).
    private func deletable(_ row: ConvRow) -> Bool {
        row.kind == "task" || (row.kind == "schedule" && row.ended)
    }

    @ViewBuilder
    private func conversation(_ row: ConvRow) -> some View {
        if picking && pinned {
            pickRow(row)
        } else {
            let showDelete = pinned && hoveredRow == row.id && deletable(row)
            openRow(row, reserveTrailing: showDelete)
                .overlay(alignment: .trailing) {
                    if showDelete {
                        Button { askDelete([row]) } label: {
                            Image(systemName: "trash")
                                .font(.system(size: 11, weight: .medium))
                                .foregroundStyle(.secondary)
                                .frame(width: 24, height: 24)
                                .contentShape(.rect)
                        }
                        .buttonStyle(.plain)
                        .padding(.trailing, 4)
                        .help(model.t("conv.delete"))
                        .accessibilityLabel(model.t("conv.delete"))
                    }
                }
                .onHover { inside in
                    if inside { hoveredRow = row.id } else if hoveredRow == row.id { hoveredRow = nil }
                }
                .contextMenu {
                    if deletable(row) {
                        Button(model.t("conv.delete"), role: .destructive) { askDelete([row]) }
                    }
                }
        }
    }

    private func pickRow(_ row: ConvRow) -> some View {
        let on = picked.contains(row.id)
        let can = deletable(row)
        return Button {
            if on { picked.remove(row.id) } else if can { picked.insert(row.id) }
        } label: {
            HStack(alignment: .top, spacing: 9) {
                Image(systemName: on ? "checkmark.circle.fill" : "circle")
                    .foregroundStyle(on ? AnyShapeStyle(WorkspaceStyle.ink) : AnyShapeStyle(.secondary))
                    .frame(width: 16)
                    .padding(.top, 2)
                Text(row.title ?? model.t("home.chat")).lineLimit(1)
            }
            .font(.system(size: 13, weight: .medium))
            .modifier(SidebarRowLayout(pinned: true))
            .contentShape(.rect)
        }
        .buttonStyle(SidebarMorphButtonStyle())
        .disabled(!can)
        .opacity(can ? 1 : 0.45)
        .help(can ? "" : model.t("conv.err.schedule_active"))
        .accessibilityAddTraits(on ? .isSelected : [])
    }

    private func pickBar(_ sections: [(SidebarSection, [ConvRow])]) -> some View {
        let all = sections.flatMap(\.1).filter(deletable)
        let rows = all.filter { picked.contains($0.id) }
        return VStack(spacing: 6) {
            Divider()
            HStack(spacing: 8) {
                Button(model.t(picked.count == all.count && !all.isEmpty ? "conv.pick.none" : "conv.pick.all")) {
                    picked = picked.count == all.count ? [] : Set(all.map(\.id))
                }
                .buttonStyle(.plain)
                .font(.caption)
                .foregroundStyle(.secondary)
                .disabled(all.isEmpty)
                Spacer(minLength: 0)
                Button(String(format: model.t("conv.pick.delete"), rows.count), role: .destructive) {
                    askDelete(rows)
                }
                .buttonStyle(ToolbarPillButtonStyle())
                .disabled(rows.isEmpty)
            }
            .padding(.horizontal, 8)
            .padding(.bottom, 6)
        }
    }

    private func askDelete(_ rows: [ConvRow]) {
        guard !rows.isEmpty else { return }
        deleteError = nil
        pendingDelete = rows
    }

    private func runDelete(_ rows: [ConvRow]) {
        let ids = rows.map(\.id)
        Task {
            let result = await model.store.deleteConversations(ids)
            if result.ok {
                picked.subtract(ids)
                if picked.isEmpty { picking = false }
                if case .conversation(let current) = destination, ids.contains(current) {
                    onSelect(.conversation("general"))
                }
                await model.refreshHome()
            } else {
                deleteError = model.t(result.reasonKey ?? "action.failed")
            }
        }
    }

    private var deleteTitle: String {
        pendingDelete.count == 1
            ? String(format: model.t("conv.delete_one"), pendingDelete[0].title ?? model.t("home.chat"))
            : String(format: model.t("conv.delete_many"), pendingDelete.count)
    }

    private var deleteMessage: String {
        let running = pendingDelete.filter { !$0.ended }.count
        let base = model.t("conv.delete_detail")
        return running == 0 ? base : base + "\n" + String(format: model.t("conv.delete_running"), running)
    }

    private var newConversationButton: some View {
        let title = model.t("conv.new")
        let selected = destination == .newConversation
        return Button { onSelect(.newConversation) } label: {
            Image(systemName: "plus")
                .font(.system(size: 12, weight: .semibold))
                .frame(width: pinned ? 26 : nil, height: 26)
                .frame(maxWidth: pinned ? nil : .infinity)
                .background(selected ? WorkspaceStyle.surface : .clear, in: .rect(cornerRadius: 7))
                .contentShape(.rect)
        }
        .buttonStyle(SidebarMorphButtonStyle())
        .keyboardShortcut("n", modifiers: .command)
        .help("\(title) ⌘N")
        .accessibilityLabel(title)
        .modifier(tip(.destination(.newConversation), title: title, shortcut: "⌘N"))
    }

    private func headerIcon(_ icon: String, label: String, action: @escaping () -> Void) -> some View {
        Button(action: action) {
            Image(systemName: icon)
                .font(.system(size: 11, weight: .semibold))
                .frame(width: 26, height: 26)
                .contentShape(.rect)
        }
        .buttonStyle(SidebarMorphButtonStyle())
        .help(label)
        .accessibilityLabel(label)
    }

    private func openRow(_ row: ConvRow, reserveTrailing: Bool = false) -> some View {
        let target = WorkspaceDestination.conversation(row.id)
        return item(target: target, title: row.title ?? model.t("home.chat")) {
            HStack(alignment: .top, spacing: 9) {
                Image(systemName: row.kind == "schedule" ? "calendar" : "bubble.left")
                    .foregroundStyle(.secondary)
                    .frame(width: 16)
                    .padding(.top, pinned ? 2 : 0)
                if pinned {
                    VStack(alignment: .leading, spacing: 3) {
                        Text(row.title ?? model.t("home.chat")).lineLimit(1)
                        if let state = row.stateText, !state.isEmpty {
                            Text(state).font(.caption2).foregroundStyle(.secondary).lineLimit(1)
                        }
                        if let waiting = row.waiting {
                            Text(waiting).font(.caption2).foregroundStyle(.secondary).lineLimit(2)
                        }
                    }
                    .padding(.trailing, reserveTrailing ? 24 : 0)
                }
            }
        }
        .accessibilityValue([row.stateText, row.waiting].compactMap { $0 }.joined(separator: " · "))
    }

    private func nav(_ title: String, icon: String, target: WorkspaceDestination, shortcut: String? = nil) -> some View {
        let needsAttention = target == .conversation("general") && model.needsYouCount > 0 && !model.quarantined
        return item(target: target, title: title, shortcut: shortcut) {
            HStack {
                rowLabel(title, icon: icon)
                if pinned && needsAttention {
                    Spacer(minLength: 4)
                    Text("\(model.needsYouCount)")
                        .font(.caption2.weight(.semibold).monospacedDigit())
                        .foregroundStyle(WorkspaceStyle.onInk)
                        .padding(.horizontal, 6)
                        .padding(.vertical, 2)
                        .background(WorkspaceStyle.ink, in: Capsule())
                }
            }
            .overlay(alignment: .topTrailing) {
                if !pinned && needsAttention {
                    Circle().fill(WorkspaceStyle.ink).frame(width: 5, height: 5)
                        .offset(x: 4, y: -3)
                }
            }
        }
        .accessibilityValue(needsAttention ? String(format: model.t("conv.section.needs_you"), model.needsYouCount) : "")
    }

    /// 极速模式全局开关（设置 tasks.fast_mode）：之后新开的任务按极速方式跑
    private var fastToggle: some View {
        let on = model.settings["tasks.fast_mode"]?.boolValue ?? false
        let title = model.t("sidebar.fast")
        let tipTitle = model.t(on ? "sidebar.fast.tip_on" : "sidebar.fast.tip_off")
        return Button { setFastMode(!on) } label: {
            HStack(spacing: 9) {
                Image(systemName: "bolt")
                    .symbolVariant(on ? .fill : .none)
                    .foregroundStyle(on ? WorkspaceStyle.tint : Color.secondary)
                    .frame(width: 16)
                if pinned {
                    Text(title).lineLimit(1)
                    Spacer(minLength: 4)
                    Toggle(title, isOn: Binding(get: { on }, set: { setFastMode($0) }))
                        .toggleStyle(.switch)
                        .controlSize(.mini)
                        .labelsHidden()
                }
            }
            .font(.system(size: 13, weight: .medium))
            .modifier(SidebarRowLayout(pinned: pinned))
        }
        .buttonStyle(SidebarMorphButtonStyle())
        .disabled(!model.canSend)
        .accessibilityLabel(tipTitle)
        .modifier(tip(.fast, title: tipTitle))
    }

    private func setFastMode(_ value: Bool) {
        Task { _ = try? await model.call("settings.set", ["key": .string("tasks.fast_mode"), "value": .bool(value)]) }
    }

    private func rowLabel(_ title: String, icon: String) -> some View {
        HStack(spacing: 9) {
            Image(systemName: icon).frame(width: 16)
            if pinned { Text(title).lineLimit(1) }
        }
    }

    private func item<Content: View>(target: WorkspaceDestination, title: String, shortcut: String? = nil,
                                     @ViewBuilder label: () -> Content) -> some View {
        let selected = destination == target
        return Button { onSelect(target) } label: {
            label()
                .font(.system(size: 13, weight: selected ? .semibold : .medium))
                .modifier(SidebarRowLayout(pinned: pinned))
                .background(selected ? WorkspaceStyle.surface : .clear, in: .rect(cornerRadius: 9))
                .overlay {
                    RoundedRectangle(cornerRadius: 9)
                        .strokeBorder(selected ? WorkspaceStyle.line : .clear, lineWidth: 0.75)
                        .allowsHitTesting(false)
                }
                .contentShape(.rect)
        }
        .buttonStyle(SidebarMorphButtonStyle())
        .accessibilityLabel(title)
        .accessibilityAddTraits(selected ? .isSelected : [])
        .modifier(tip(.destination(target), title: title, shortcut: shortcut))
    }

    private func tip(_ id: SidebarTipID, title: String, shortcut: String? = nil) -> some ViewModifier {
        SidebarTipAnchor(id: id, label: SidebarTipLabel(title: title, shortcut: shortcut),
                         hovered: $hovered)
    }
}

private struct SidebarRowLayout: ViewModifier {
    let pinned: Bool

    func body(content: Content) -> some View {
        content
            .padding(.horizontal, pinned ? 10 : 0)
            .padding(.vertical, pinned ? 6 : 0)
            .frame(maxWidth: .infinity, alignment: pinned ? .leading : .center)
            .frame(minHeight: pinned ? 32 : 34)
            .contentShape(Rectangle())
    }
}
