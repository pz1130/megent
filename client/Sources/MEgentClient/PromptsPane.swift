import AppKit
import MEgentCore
import SwiftUI

// MARK: - Note Card Color Themes (5 Swatches)

private enum PromptNoteColor: Int, CaseIterable, Identifiable {
    case amber = 0
    case charcoal = 1
    case crimson = 2
    case teal = 3
    case slateBlue = 4

    var id: Int { rawValue }

    /// Solid circle swatch color (matching the 5 circular swatches).
    var swatch: Color {
        switch self {
        case .amber: adaptive(light: (0.980, 0.700, 0.020), dark: (0.980, 0.740, 0.140))
        case .charcoal: adaptive(light: (0.110, 0.115, 0.130), dark: (0.780, 0.800, 0.840))
        case .crimson: adaptive(light: (0.875, 0.060, 0.100), dark: (0.945, 0.300, 0.320))
        case .teal: adaptive(light: (0.020, 0.610, 0.520), dark: (0.160, 0.760, 0.660))
        case .slateBlue: adaptive(light: (0.105, 0.305, 0.390), dark: (0.340, 0.640, 0.780))
        }
    }

    /// Soft tinted card fill.
    var cardBackground: Color {
        switch self {
        case .amber: adaptive(light: (0.996, 0.968, 0.880), dark: (0.235, 0.195, 0.095))
        case .charcoal: adaptive(light: (0.948, 0.952, 0.958), dark: (0.165, 0.170, 0.185))
        case .crimson: adaptive(light: (0.992, 0.905, 0.910), dark: (0.250, 0.125, 0.135))
        case .teal: adaptive(light: (0.886, 0.968, 0.952), dark: (0.100, 0.215, 0.195))
        case .slateBlue: adaptive(light: (0.898, 0.930, 0.945), dark: (0.120, 0.185, 0.220))
        }
    }

    /// Stronger tinted fill when selected.
    var selectedBackground: Color {
        switch self {
        case .amber: adaptive(light: (0.992, 0.945, 0.800), dark: (0.295, 0.240, 0.110))
        case .charcoal: adaptive(light: (0.915, 0.922, 0.932), dark: (0.210, 0.218, 0.235))
        case .crimson: adaptive(light: (0.988, 0.865, 0.875), dark: (0.310, 0.150, 0.160))
        case .teal: adaptive(light: (0.835, 0.948, 0.925), dark: (0.125, 0.270, 0.245))
        case .slateBlue: adaptive(light: (0.855, 0.902, 0.922), dark: (0.150, 0.235, 0.280))
        }
    }

    /// Primary title & icon color inside the tinted card.
    var foreground: Color {
        switch self {
        case .amber: adaptive(light: (0.820, 0.545, 0.015), dark: (0.990, 0.800, 0.300))
        case .charcoal: adaptive(light: (0.110, 0.120, 0.140), dark: (0.930, 0.940, 0.960))
        case .crimson: adaptive(light: (0.835, 0.110, 0.145), dark: (0.985, 0.460, 0.480))
        case .teal: adaptive(light: (0.030, 0.495, 0.425), dark: (0.320, 0.860, 0.760))
        case .slateBlue: adaptive(light: (0.105, 0.310, 0.400), dark: (0.500, 0.780, 0.900))
        }
    }

    /// Subtitle / secondary metadata color inside the tinted card.
    var secondaryForeground: Color {
        foreground.opacity(0.75)
    }

    /// Checkmark tint inside the circular swatch.
    var swatchCheckmark: Color {
        switch self {
        case .charcoal: adaptive(light: (1, 1, 1), dark: (0.10, 0.11, 0.13))
        default: .white
        }
    }

    static func defaultFor(groupIndex: Int, itemIndex: Int) -> PromptNoteColor {
        let cycle: [PromptNoteColor] = [.charcoal, .crimson, .amber, .slateBlue, .teal]
        return cycle[abs(groupIndex + itemIndex) % cycle.count]
    }

    private func adaptive(
        light: (CGFloat, CGFloat, CGFloat),
        dark: (CGFloat, CGFloat, CGFloat)
    ) -> Color {
        Color(nsColor: NSColor(name: nil) { appearance in
            let isDark = appearance.bestMatch(from: [.darkAqua, .aqua]) == .darkAqua
            let c = isDark ? dark : light
            return NSColor(srgbRed: c.0, green: c.1, blue: c.2, alpha: 1)
        })
    }
}

// MARK: - Left Note Card

private struct PromptNoteCard: View {
    let row: PromptRow
    let subtitle: String
    let color: PromptNoteColor
    let isSelected: Bool
    let editedText: String
    let reduceMotion: Bool
    let action: () -> Void

    @UIState private var isHovered = false

    var body: some View {
        Button(action: action) {
            VStack(alignment: .leading, spacing: 10) {
                Text(row.title)
                    .font(.system(size: 13.5, weight: .semibold))
                    .foregroundStyle(color.foreground)
                    .lineLimit(1)
                    .truncationMode(.tail)
                    .frame(maxWidth: .infinity, alignment: .leading)

                HStack(spacing: 6) {
                    Text(subtitle)
                        .font(.system(size: 11.5, weight: .medium))
                        .foregroundStyle(color.secondaryForeground)
                        .lineLimit(1)

                    if row.edited {
                        Text("·")
                            .font(.system(size: 11.5, weight: .bold))
                            .foregroundStyle(color.secondaryForeground)
                        Text(editedText)
                            .font(.system(size: 11, weight: .semibold))
                            .foregroundStyle(color.foreground)
                    }

                    Spacer(minLength: 4)

                    if row.notice || row.defaultUpdated {
                        Image(systemName: "exclamationmark.triangle")
                            .font(.system(size: 12, weight: .medium))
                            .foregroundStyle(color.foreground)
                    } else if row.edited {
                        Image(systemName: "pencil.circle")
                            .font(.system(size: 12.5, weight: .medium))
                            .foregroundStyle(color.secondaryForeground)
                    }
                }
            }
            .padding(.horizontal, 15)
            .padding(.vertical, 14)
            .background(
                isSelected ? color.selectedBackground : color.cardBackground,
                in: RoundedRectangle(cornerRadius: 12, style: .continuous)
            )
            .overlay {
                RoundedRectangle(cornerRadius: 12, style: .continuous)
                    .strokeBorder(
                        isSelected ? color.foreground.opacity(0.28) : (isHovered ? color.foreground.opacity(0.14) : .clear),
                        lineWidth: isSelected ? 1.25 : 0.75
                    )
                    .allowsHitTesting(false)
            }
            .scaleEffect(reduceMotion ? 1 : (isSelected ? 1.015 : 1))
            .contentShape(RoundedRectangle(cornerRadius: 12, style: .continuous))
        }
        .buttonStyle(.plain)
        .onHover { isHovered = $0 }
        .animation(reduceMotion ? nil : .easeOut(duration: 0.16), value: isSelected)
        .animation(reduceMotion ? nil : .easeOut(duration: 0.14), value: isHovered)
        .accessibilityAddTraits(isSelected ? .isSelected : [])
    }
}

// MARK: - PromptsPane

struct PromptsPane: View {
    @Environment(AppModel.self) private var model
    @Environment(\.accessibilityReduceMotion) private var reduceMotion
    @AppStorage("prompts.noteColorsJSON") private var noteColorsJSON = "{}"
    @Binding var dirty: Bool

    @UIState private var list: PromptList?
    @UIState private var selected: String?
    @UIState private var pendingSelection: String?
    @UIState private var detail: PromptDetail?
    @UIState private var draft = Draft<[String: String]>([:])
    @UIState private var baseVersion = ""
    @UIState private var errors: [PromptPartError] = []
    @UIState private var message: String?
    @UIState private var busy = false
    @UIState private var searchQuery = ""
    @UIState private var confirmDiscard = false
    @UIState private var confirmSave = false
    @UIState private var showHistory = false
    @UIState private var historical: PromptDetail?
    @UIState private var request = 0
    @UIState private var historyRequest = 0
    @UIState private var confirmAction = false
    @UIState private var pendingAction: (() async -> Bool)?

    private func t(_ key: String) -> String { model.t(key) }

    // MARK: - Color Persistence Helpers

    private var savedColorMap: [String: Int] {
        guard let data = noteColorsJSON.data(using: .utf8),
              let map = try? JSONDecoder().decode([String: Int].self, from: data)
        else { return [:] }
        return map
    }

    private func setColor(_ color: PromptNoteColor, for itemId: String) {
        var map = savedColorMap
        map[itemId] = color.rawValue
        if let data = try? JSONEncoder().encode(map),
           let encoded = String(data: data, encoding: .utf8) {
            noteColorsJSON = encoded
        }
    }

    private func noteColor(for itemId: String, groupIndex: Int, itemIndex: Int) -> PromptNoteColor {
        if let raw = savedColorMap[itemId], let color = PromptNoteColor(rawValue: raw) {
            return color
        }
        return PromptNoteColor.defaultFor(groupIndex: groupIndex, itemIndex: itemIndex)
    }

    private func noteColor(for itemId: String) -> PromptNoteColor {
        if let raw = savedColorMap[itemId], let color = PromptNoteColor(rawValue: raw) {
            return color
        }
        if let list {
            for (gIdx, group) in list.groups.enumerated() {
                var runningIndex = 0
                for section in group.sections {
                    for row in section.items {
                        if row.id == itemId {
                            return PromptNoteColor.defaultFor(groupIndex: gIdx, itemIndex: runningIndex)
                        }
                        runningIndex += 1
                    }
                }
            }
        }
        return .slateBlue
    }

    private func requestSelect(_ next: String?) {
        guard next != selected else { return }
        if draft.isEdited {
            pendingSelection = next
            confirmDiscard = true
        } else {
            select(next)
        }
    }

    // MARK: - Body

    var body: some View {
        HStack(spacing: 0) {
            notesSidebar
                .frame(width: 280)
                .disabled(busy)

            Rectangle()
                .fill(WorkspaceStyle.line)
                .frame(width: 0.75)

            editorColumn
                .disabled(busy || !model.connected || model.versionMismatch)
        }
        .background(WorkspaceStyle.surface)
        .task { await reload() }
        .onChange(of: model.promptsRevision) { Task { await reload() } }
        .onChange(of: model.syncRevision) { Task { await reload() } }
        .onChange(of: draft.isEdited) { dirty = draft.isEdited }
        .confirmationDialog(t("prompts.discard_edits"), isPresented: $confirmDiscard) {
            Button(t("prompts.discard_pending"), role: .destructive) { select(pendingSelection) }
            Button(t("common.cancel"), role: .cancel) { pendingSelection = nil }
        }
        .confirmationDialog(detail?.saveWarning ?? "", isPresented: $confirmSave) {
            Button(t("prompts.save")) { Task { await save() } }
            Button(t("common.cancel"), role: .cancel) {}
        }
        .confirmationDialog(t("prompts.discard_edits"), isPresented: $confirmAction) {
            Button(t("prompts.discard_pending"), role: .destructive) {
                if let perform = pendingAction {
                    pendingAction = nil
                    Task { await action(allowDiscard: true, perform) }
                }
            }
            Button(t("common.cancel"), role: .cancel) { pendingAction = nil }
        }
        .sheet(isPresented: $showHistory, onDismiss: { historyRequest += 1 }) { historyView }
    }

    // MARK: - Left Sidebar (Search + Tinted Note Cards)

    private var notesSidebar: some View {
        let query = searchQuery.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()

        return VStack(alignment: .leading, spacing: 0) {
            // Search field
            HStack(spacing: 8) {
                Image(systemName: "magnifyingglass")
                    .font(.system(size: 13, weight: .medium))
                    .foregroundStyle(.secondary)
                TextField(t("prompts.search"), text: $searchQuery)
                    .textFieldStyle(.plain)
                    .font(.system(size: 13))
                if !searchQuery.isEmpty {
                    Button {
                        searchQuery = ""
                    } label: {
                        Image(systemName: "xmark.circle.fill")
                            .font(.system(size: 12))
                            .foregroundStyle(.tertiary)
                    }
                    .buttonStyle(.plain)
                }
            }
            .padding(.horizontal, 11)
            .padding(.vertical, 8)
            .background(WorkspaceStyle.surface, in: RoundedRectangle(cornerRadius: 8, style: .continuous))
            .overlay {
                RoundedRectangle(cornerRadius: 8, style: .continuous)
                    .strokeBorder(WorkspaceStyle.lineStrong, lineWidth: 0.75)
                    .allowsHitTesting(false)
            }
            .padding(.horizontal, 16)
            .padding(.top, 16)
            .padding(.bottom, 12)

            ScrollView {
                LazyVStack(alignment: .leading, spacing: 18) {
                    if let list {
                        ForEach(Array(list.groups.enumerated()), id: \.element.id) { groupIndex, group in
                            let matchedSections = group.sections.compactMap { section -> (PromptSection, [(Int, PromptRow)])? in
                                let rows = Array(section.items.enumerated()).filter { _, row in
                                    query.isEmpty
                                        || row.title.lowercased().contains(query)
                                        || group.title.lowercased().contains(query)
                                        || section.title.lowercased().contains(query)
                                }
                                return rows.isEmpty ? nil : (section, rows)
                            }

                            if !matchedSections.isEmpty {
                                VStack(alignment: .leading, spacing: 11) {
                                    Text(group.title)
                                        .font(.system(size: 14, weight: .bold))
                                        .foregroundStyle(.primary)
                                        .padding(.horizontal, 2)

                                    ForEach(matchedSections, id: \.0.id) { section, rows in
                                        VStack(spacing: 10) {
                                            ForEach(rows, id: \.1.id) { itemIndex, row in
                                                let subtitle = group.sections.count > 1 ? section.title : group.title
                                                PromptNoteCard(
                                                    row: row,
                                                    subtitle: subtitle,
                                                    color: noteColor(for: row.id, groupIndex: groupIndex, itemIndex: itemIndex),
                                                    isSelected: selected == row.id,
                                                    editedText: t("prompts.edited"),
                                                    reduceMotion: reduceMotion
                                                ) {
                                                    requestSelect(row.id)
                                                }
                                            }
                                        }
                                    }
                                }
                            }
                        }
                    } else if message == nil {
                        HStack {
                            Spacer()
                            ProgressView().padding(.top, 28)
                            Spacer()
                        }
                    }
                }
                .padding(.horizontal, 16)
                .padding(.top, 4)
                .padding(.bottom, 20)
            }
        }
        .background(WorkspaceStyle.surface)
    }

    // MARK: - Right Editor Column

    private var editorColumn: some View {
        VStack(spacing: 0) {
            // Top bar matching "Edit Note" + dark action button
            editorHeader
            Rectangle()
                .fill(WorkspaceStyle.line)
                .frame(height: 0.75)

            ScrollView {
                VStack(alignment: .leading, spacing: 20) {
                    if let message {
                        WorkspaceNotice(text: message)
                        if message == t("prompts.load_failed") {
                            Button(t("prompts.retry")) { Task { await reload() } }
                                .buttonStyle(ToolbarPillButtonStyle())
                        }
                    }

                    if let detail {
                        if detail.kind == "task", let status = list?.task {
                            taskStatus(status)
                        }

                        // Description & version info
                        VStack(alignment: .leading, spacing: 6) {
                            Text(detail.desc)
                                .font(.system(size: 13))
                                .foregroundStyle(.secondary)
                                .fixedSize(horizontal: false, vertical: true)
                                .featureHint()

                            HStack(spacing: 8) {
                                StatusPill(text: t("prompts.editing") + detail.editingVersion, muted: true)
                                if detail.activeVersion != detail.editingVersion {
                                    StatusPill(text: t("prompts.active") + detail.activeVersion, muted: true)
                                }
                            }
                        }

                        if let notice = detail.noticeText {
                            WorkspaceNotice(text: notice)
                        }
                        if detail.defaultUpdated {
                            WorkspaceNotice(text: t("prompts.default_updated"))
                        }

                        // Clean bordered text editors
                        VStack(alignment: .leading, spacing: 18) {
                            ForEach(detail.parts) { part in
                                editor(part, style: detail.style)
                            }
                        }

                        // "Change Note Color" circular swatch picker
                        colorPickerSection(for: detail.itemId)
                    } else if list == nil && message == nil {
                        HStack {
                            Spacer()
                            ProgressView().padding(.top, 48)
                            Spacer()
                        }
                    }
                }
                .padding(.horizontal, 28)
                .padding(.vertical, 22)
                .frame(maxWidth: .infinity, alignment: .leading)
            }
        }
        .background(WorkspaceStyle.surface)
    }

    private var editorHeader: some View {
        HStack(spacing: 12) {
            Text(detail?.title ?? t("settings.prompts"))
                .font(.system(size: 15.5, weight: .bold))
                .foregroundStyle(.primary)
                .lineLimit(1)

            if draft.isEdited {
                StatusPill(text: t("prompts.edited"), showDot: true)
            }

            Spacer(minLength: 8)

            if let detail {
                if busy {
                    ProgressView().controlSize(.small)
                }

                Button(t("prompts.history")) {
                    historical = nil
                    showHistory = true
                }
                .buttonStyle(ToolbarPillButtonStyle())

                Button(t("prompts.restore_default")) {
                    Task { await use(detail.itemId, version: "default") }
                }
                .disabled(detail.editingVersion == detail.defaultVersion)
                .buttonStyle(ToolbarPillButtonStyle())

                Button(t("prompts.save")) {
                    if detail.saveWarning != nil { confirmSave = true }
                    else { Task { await save() } }
                }
                .disabled(!draft.isEdited)
                .buttonStyle(PrimaryBrandButtonStyle(compact: true))
            }
        }
        .padding(.horizontal, 28)
        .frame(height: 58)
        .background(WorkspaceStyle.surface)
    }

    private func colorPickerSection(for itemId: String) -> some View {
        let current = noteColor(for: itemId)
        return VStack(alignment: .leading, spacing: 12) {
            Text(t("prompts.change_color"))
                .font(.system(size: 14, weight: .bold))
                .foregroundStyle(.primary)

            HStack(spacing: 10) {
                ForEach(PromptNoteColor.allCases) { color in
                    let isSelected = color == current
                    Button {
                        withAnimation(reduceMotion ? nil : .easeOut(duration: 0.16)) {
                            setColor(color, for: itemId)
                        }
                    } label: {
                        ZStack {
                            Circle()
                                .fill(color.swatch)
                                .frame(width: 28, height: 28)
                            if isSelected {
                                Image(systemName: "checkmark")
                                    .font(.system(size: 12, weight: .bold))
                                    .foregroundStyle(color.swatchCheckmark)
                            }
                        }
                        .padding(2)
                        .overlay {
                            Circle()
                                .strokeBorder(isSelected ? color.swatch.opacity(0.45) : .clear, lineWidth: 1.5)
                        }
                    }
                    .buttonStyle(.plain)
                    .accessibilityAddTraits(isSelected ? .isSelected : [])
                }
            }
        }
        .padding(.top, 4)
    }

    @ViewBuilder
    private func taskStatus(_ status: PromptTaskStatus) -> some View {
        VStack(alignment: .leading, spacing: 8) {
            Text(status.stateText)
                .font(.system(size: 13.5, weight: .semibold))
            if let note = status.noteText {
                Text(note)
                    .font(.caption)
                    .foregroundStyle(.secondary)
            }
            HStack(spacing: 8) {
                if status.latest != status.current {
                    Button(t("prompts.discard_pending")) {
                        Task { await action { await model.store.discardTaskSet() } }
                    }
                    .buttonStyle(ToolbarPillButtonStyle())
                }
                if ["not_applied", "failed"].contains(status.state) {
                    Button(t("prompts.retest")) {
                        Task { await action(preserveDraft: true) { await model.store.retestTaskSet() } }
                    }
                    .buttonStyle(ToolbarPillButtonStyle())
                }
                Menu(t("prompts.used_sets")) {
                    ForEach(status.usedSets, id: \.self) { version in
                        Button(version) { Task { await action { await model.store.useTaskSet(version) } } }
                    }
                }
                .menuStyle(.borderlessButton)
                .fixedSize()
                .padding(.horizontal, 10)
                .padding(.vertical, 5)
                .background(WorkspaceStyle.surface, in: Capsule())
                .overlay(Capsule().strokeBorder(WorkspaceStyle.line, lineWidth: 0.75))
            }
        }
        .padding(14)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(WorkspaceStyle.canvas, in: RoundedRectangle(cornerRadius: 10, style: .continuous))
        .overlay {
            RoundedRectangle(cornerRadius: 10, style: .continuous)
                .strokeBorder(WorkspaceStyle.line, lineWidth: 0.75)
                .allowsHitTesting(false)
        }
    }

    private func editor(_ part: PromptPart, style: String) -> some View {
        VStack(alignment: .leading, spacing: 8) {
            Text(t("prompts.part." + part.name))
                .font(.system(size: 13.5, weight: .semibold))
                .foregroundStyle(.primary)

            PromptTextView(text: Binding(
                get: { draft.value[part.name] ?? "" },
                set: { draft.value[part.name] = $0 }
            ))
            .frame(minHeight: 80, alignment: .top)
            .padding(.horizontal, 16)
            .padding(.vertical, 12)
            .background(WorkspaceStyle.surface, in: RoundedRectangle(cornerRadius: 8, style: .continuous))
            .overlay {
                RoundedRectangle(cornerRadius: 8, style: .continuous)
                    .strokeBorder(WorkspaceStyle.lineStrong, lineWidth: 0.75)
                    .allowsHitTesting(false)
            }

            if !part.placeholders.isEmpty {
                Text(t("prompts.must_keep") + part.placeholders.map {
                    style == "dollar" ? "$" + $0 : "{" + $0 + "}"
                }.joined(separator: "  "))
                .font(.system(size: 11.5, design: .monospaced))
                .foregroundStyle(.secondary)
                .textSelection(.enabled)
            }

            if style == "dollar" {
                Text(t("prompts.dollar_hint"))
                    .font(.caption)
                    .foregroundStyle(.secondary)
                    .featureHint()
            }

            ForEach(Array(errors.filter { $0.part == part.name }.enumerated()), id: \.offset) { _, error in
                VStack(alignment: .leading, spacing: 2) {
                    if !error.missing.isEmpty { Text(t("prompts.err.missing") + error.missing.joined(separator: ", ")) }
                    if !error.extra.isEmpty { Text(t("prompts.err.extra") + error.extra.joined(separator: ", ")) }
                    if error.syntax { Text(t("prompts.err.syntax")) }
                    if error.empty { Text(t("prompts.err.empty")) }
                    if error.tooLong { Text(t("prompts.err.too_long")) }
                }
                .font(.caption)
                .foregroundStyle(.red)
            }
        }
    }

    // MARK: - History Sheet

    private var historyView: some View {
        let activeColor = detail.map { noteColor(for: $0.itemId) } ?? .slateBlue
        return VStack(alignment: .leading, spacing: 14) {
            HStack {
                Text(t("prompts.history")).font(.headline)
                Spacer()
                Button(t("common.close")) { showHistory = false }
                    .buttonStyle(ToolbarPillButtonStyle())
            }
            if let detail {
                HStack(alignment: .top, spacing: 14) {
                    ScrollView {
                        VStack(spacing: 8) {
                            ForEach(detail.history) { row in
                                let isCurrent = historical?.version == row.version
                                Button {
                                    historyRequest += 1
                                    let ticket = historyRequest
                                    Task {
                                        let result = await model.store.prompt(detail.itemId, version: row.version)
                                        guard ticket == historyRequest, showHistory, selected == detail.itemId else { return }
                                        if let result { historical = result }
                                        else { message = t("prompts.save_failed") }
                                    }
                                } label: {
                                    VStack(alignment: .leading, spacing: 3) {
                                        Text(row.version + (row.isDefault ? " · " + t("prompts.default_label") : ""))
                                            .font(.system(size: 12.5, weight: .semibold))
                                            .foregroundStyle(isCurrent ? activeColor.foreground : .primary)
                                        if let at = row.createdAt {
                                            Text(at)
                                                .font(.caption2)
                                                .foregroundStyle(isCurrent ? activeColor.secondaryForeground : .secondary)
                                        }
                                    }
                                    .frame(maxWidth: .infinity, alignment: .leading)
                                    .padding(11)
                                    .background(
                                        isCurrent ? activeColor.selectedBackground : WorkspaceStyle.canvas,
                                        in: RoundedRectangle(cornerRadius: 10, style: .continuous)
                                    )
                                }
                                .buttonStyle(.plain)
                            }
                        }
                    }
                    .frame(width: 210)

                    if let historical {
                        ScrollView {
                            VStack(alignment: .leading, spacing: 12) {
                                Text(historical.version).font(.headline)
                                ForEach(historical.parts) { part in
                                    Text(t("prompts.part." + part.name)).font(.subheadline.weight(.semibold))
                                    PromptTextView(text: .constant(part.text), editable: false, fontSize: 12.5)
                                        .padding(.horizontal, 14)
                                        .padding(.vertical, 10)
                                        .frame(maxWidth: .infinity, alignment: .leading)
                                        .background(WorkspaceStyle.surface, in: RoundedRectangle(cornerRadius: 8, style: .continuous))
                                        .overlay {
                                            RoundedRectangle(cornerRadius: 8, style: .continuous)
                                                .strokeBorder(WorkspaceStyle.lineStrong, lineWidth: 0.75)
                                        }
                                }
                            }
                            .frame(maxWidth: .infinity, alignment: .leading)
                        }
                    }
                }
                if let historical {
                    HStack {
                        Spacer()
                        Button(t("prompts.use_this")) {
                            showHistory = false
                            Task { await use(historical.itemId, version: historical.version) }
                        }
                        .disabled(busy)
                        .buttonStyle(PrimaryBrandButtonStyle(compact: true))
                    }
                }
            }
        }
        .padding(24)
        .frame(minWidth: 760, minHeight: 520)
        .background(WorkspaceStyle.surface)
    }

    // MARK: - Data & Actions

    private func select(_ id: String?) {
        request += 1
        selected = id; detail = nil; draft = Draft([:]); dirty = false
        errors = []; message = nil
        Task { await reload() }
    }

    private func reload(force: Bool = false) async {
        request += 1
        let ticket = request
        guard let fresh = await model.store.prompts() else {
            if ticket == request { message = t("prompts.load_failed") }
            return
        }
        guard ticket == request else { return }
        list = fresh
        if selected == nil { selected = fresh.groups.first?.sections.first?.items.first?.id }
        guard let id = selected else { return }
        guard let fetched = await model.store.prompt(id) else {
            if ticket == request && selected == id { message = t("prompts.load_failed") }
            return
        }
        guard ticket == request, selected == id else { return }
        if message == t("prompts.load_failed") { message = nil }
        // Keep the text AND its original optimistic-lock version together while editing.
        if force || !draft.isEdited {
            detail = fetched
            draft = Draft(Dictionary(uniqueKeysWithValues: fetched.parts.map { ($0.name, $0.text) }))
            baseVersion = fetched.editingVersion
            dirty = false
        }
    }

    private func save() async {
        guard let detail, !busy else { return }
        busy = true; errors = []; message = nil
        let result = await model.store.savePrompt(detail.itemId, parts: draft.value, baseVersion: baseVersion)
        switch result {
        case .saved: await reload(force: true)
        case .conflict: message = t("prompts.conflict_reload"); await reload(force: true)
        case .invalid(let found): errors = found
        case .failed: message = t("prompts.save_failed")
        }
        busy = false
    }

    private func use(_ id: String, version: String) async {
        await action { await model.store.usePrompt(id, version: version) }
    }

    private func action(preserveDraft: Bool = false, allowDiscard: Bool = false,
                        _ perform: @escaping () async -> Bool) async {
        if draft.isEdited && !preserveDraft && !allowDiscard {
            pendingAction = perform; confirmAction = true
            return
        }
        guard !busy else { return }
        busy = true; errors = []; message = nil
        if await perform() { await reload(force: !preserveDraft) }
        else { message = t("prompts.save_failed") }
        busy = false
    }
}
