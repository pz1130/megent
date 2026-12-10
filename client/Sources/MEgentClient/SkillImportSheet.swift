import AppKit
import SwiftUI
import MEgentCore

struct SkillImportSheet: View {
    @Environment(AppModel.self) private var model
    @Environment(\.dismiss) private var dismiss
    let id: String
    @UIState private var drawer = "both"
    @UIState private var report: SkillImportReport?
    @UIState private var picks = Set<Int>()
    @UIState private var mode = ""
    @UIState private var error = ""
    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            HStack { Text(model.t("s5.import")).font(.system(size: 16, weight: .semibold)); Spacer(); Button(model.t("s5.close")) { dismiss() }.buttonStyle(ToolbarPillButtonStyle()) }
            DrawerChoice(drawer: $drawer, required: true, allowBoth: true)
            if !error.isEmpty { WorkspaceNotice(text: error) }
            ScrollView {
                VStack(alignment: .leading, spacing: 12) {
                    if let report {
                        if let note = report.scriptsNote { Text(note).padding(10).background(.orange.opacity(0.16)) }
                        ForEach(report.packs, id: \.index) { pack in
                            WorkspacePanel {
                                VStack(alignment: .leading) {
                                    Toggle(pack.name, isOn: Binding(get: { picks.contains(pack.index) }, set: {
                                        if $0 { picks.insert(pack.index) } else { picks.remove(pack.index) }
                                    }))
                                    Text(pack.intro)
                                    Text(pack.description).foregroundStyle(.secondary)
                                    Text(pack.files.joined(separator: "\n")).font(.caption.monospaced())
                                    if pack.hasScripts { Text(pack.scriptLangs.joined(separator: ", ")) }
                                    ForEach(pack.needs, id: \.what) { need in
                                        Text(need.what).foregroundStyle(need.missing ? Color.red : Color.secondary)
                                    }
                                    ForEach(Array(pack.suspicious.enumerated()), id: \.offset) { _, warning in
                                        Text([warning.file, warning.text, warning.why].compactMap { $0 }.joined(separator: " · ")).foregroundStyle(.orange)
                                    }
                                    if pack.clash { Text(model.t("skill.clash").replacingOccurrences(of: "{name}", with: pack.name)) }
                                }
                            }
                        }
                        if report.packs.contains(where: { $0.clash && picks.contains($0.index) }) {
                            ClashChoice(mode: $mode)
                        }
                        Stage5Action(model.t("s5.import")) {
                            _ = try await model.store.importConfirm(id: id, drawer: drawer, picks: picks.sorted(), onClash: mode.isEmpty ? nil : mode)
                            dismiss()
                        }.disabled(picks.isEmpty || (mode.isEmpty && report.packs.contains { $0.clash && picks.contains($0.index) }))
                    }
                }.frame(maxWidth: .infinity, alignment: .leading)
            }
        }.padding(24).frame(width: 600, height: 560)
        .task(id: drawer) {
            report = nil; picks = []; mode = ""; error = ""
            guard !drawer.isEmpty else { return }
            do {
                let loaded = try await model.store.importReport(id: id, drawer: drawer)
                guard !Task.isCancelled else { return }
                report = loaded; picks = Set(loaded.packs.map(\.index))
                error = loaded.error ?? ""
            } catch { if !Task.isCancelled { self.error = model.errorText(error) } }
        }
    }
}

struct ClashChoice: View {
    @Environment(AppModel.self) private var model
    @Binding var mode: String
    var body: some View {
        Picker(model.t("s5.clash"), selection: $mode) {
            Text(model.t("s5.choose")).tag("")
            Text(model.t("s5.replace")).tag("replace")
            Text(model.t("s5.keepBoth")).tag("keep_both")
        }
    }
}

enum SkillSheet: Identifiable {
    case review(String), preview(String), detail(String), plugin(String), market(String), pluginDetail(String)
    var id: String {
        switch self {
        case .review(let id): return "review:" + id
        case .preview(let id): return "preview:" + id
        case .detail(let id): return "detail:" + id
        case .plugin(let id): return "plugin:" + id
        case .market(let id): return "market:" + id
        case .pluginDetail(let id): return "pluginDetail:" + id
        }
    }
    static func staged(_ item: StagedImport) -> SkillSheet {
        switch item.kind {
        case "plugin": return .plugin(item.id)
        case "marketplace": return .market(item.id)
        default: return .review(item.id)
        }
    }
    static func pending(id: String, kind: String?) -> SkillSheet {
        switch kind {
        case "plugin": return .plugin(id)
        case "marketplace": return .market(id)
        default: return .review(id)
        }
    }
}

struct ImportSheetHost: View {
    let sheet: SkillSheet
    var body: some View {
        switch sheet {
        case .review(let id): SkillImportSheet(id: id)
        case .preview(let id): SkillPreviewView(id: id)
        case .detail(let id): SkillDetailView(id: id)
        case .plugin(let id): PluginImportSheet(id: id)
        case .market(let id): PluginMarketSheet(id: id)
        case .pluginDetail(let id): PluginDetailView(id: id).padding(24).frame(width: 640, height: 560)
        }
    }
}

struct SkillsList: View {
    @Environment(AppModel.self) private var model
    @UIState private var inventory: SkillInventory?
    @UIState private var pluginNames: [String: String] = [:]
    @UIState private var url = ""
    @UIState private var sheet: SkillSheet?
    @UIState private var error = ""
    @UIState private var deleteID: String?
    @UIState private var deleteExport = false
    var body: some View {
        VStack(alignment: .leading, spacing: 22) {
            if !error.isEmpty { WorkspaceNotice(text: error) }
            SettingsGroup(title: model.t("s5.importSkill")) {
                SettingsRow(label: model.t("s5.importURL")) {
                    HStack(spacing: 8) {
                        PillField(title: model.t("s5.importURL"), text: $url, prompt: "https://…", width: 240)
                        Stage5Action(model.t("s5.fetch")) { sheet = SkillSheet.staged(try await model.store.importURL(url)); url = "" }
                            .disabled(url.isEmpty)
                    }
                }
                SettingsDivider()
                SettingsLinkRow(title: model.t("s5.importFile"), icon: "folder", chevron: false) {
                    let panel = NSOpenPanel()
                    panel.canChooseDirectories = true; panel.canChooseFiles = true; panel.allowsMultipleSelection = false
                    panel.allowedContentTypes = [.zip, .folder]
                    guard panel.runModal() == .OK, let picked = panel.url else { return }
                    Task {
                        do { sheet = SkillSheet.staged(try await model.store.importPath(picked.path)) }
                        catch { self.error = model.errorText(error) }
                    }
                }
                if let inventory {
                    ForEach(inventory.imports) { row in
                        SettingsDivider()
                        SettingsRow(label: row.url ?? row.source, error: row.error) {
                            HStack(spacing: 6) {
                                if row.status == "ready" {
                                    Button(model.t("s5.review")) { sheet = SkillSheet.pending(id: row.id, kind: row.kind) }
                                        .buttonStyle(ToolbarPillButtonStyle())
                                }
                                if row.status == "url_pending" {
                                    Stage5Action(model.t("s5.fetch")) {
                                        let fetched = try await model.store.importFetch(id: row.id)
                                        if fetched.status == "ready" { sheet = SkillSheet.pending(id: row.id, kind: fetched.kind) }
                                    }
                                }
                                Stage5Action(model.t("common.cancel")) { try await model.store.importCancel(id: row.id) }
                            }
                        }
                    }
                }
            }

            if let inventory {
                SettingsGroup(title: model.t("s5.skills")) {
                    if inventory.items.isEmpty {
                        SettingsRow(label: model.t("s5.noSkills"))
                            .foregroundStyle(.secondary)
                    }
                    ForEach(Array(inventory.items.enumerated()), id: \.element.id) { index, item in
                        if index > 0 { SettingsDivider() }
                        SettingsRow(label: item.name, detail: skillDetail(item),
                                    error: item.disabledReason == "tampered"
                                        ? model.t("skill.tampered").replacingOccurrences(of: "{name}", with: item.name) : nil) {
                            HStack(spacing: 8) {
                                if item.origin != "builtin" && item.pluginId == nil {
                                    Menu {
                                        ForEach(["both", "work", "personal"], id: \.self) { target in
                                            Button {
                                                Task {
                                                    do { try await model.store.setSkillDrawer(id: item.id, drawer: target); await load() }
                                                    catch { self.error = model.errorText(error) }
                                                }
                                            } label: {
                                                if item.drawer == target { Label(model.t("import.drawer." + target), systemImage: "checkmark") }
                                                else { Text(model.t("import.drawer." + target)) }
                                            }
                                        }
                                    } label: {
                                        Image(systemName: "tray.2").font(.system(size: 12, weight: .medium))
                                            .frame(width: 24, height: 24).contentShape(.rect)
                                    }
                                    .menuStyle(.button).buttonStyle(.plain).menuIndicator(.hidden).fixedSize()
                                    .foregroundStyle(.secondary)
                                    .help(model.t("s5.drawer")).accessibilityLabel(model.t("s5.drawer"))
                                }
                                Stage5Toggle(value: item.enabled) { try await model.store.setSkillEnabled(id: item.id, $0) }
                                if item.origin != "builtin" {   // 预置的只能关，不能删
                                    Button { deleteExport = false; deleteID = item.id } label: {
                                        Image(systemName: "trash").font(.system(size: 12, weight: .medium))
                                            .frame(width: 24, height: 24).contentShape(.rect)
                                    }
                                    .buttonStyle(.plain).foregroundStyle(.secondary)
                                    .help(model.t("s5.delete")).accessibilityLabel(model.t("s5.delete"))
                                }
                                Button { sheet = .detail(item.id) } label: {
                                    Image(systemName: "chevron.right").font(.system(size: 11, weight: .semibold))
                                        .foregroundStyle(.tertiary).frame(width: 24, height: 24).contentShape(.rect)
                                }
                                .buttonStyle(.plain)
                                .help(model.t("s5.details")).accessibilityLabel(model.t("s5.details"))
                            }
                        }
                    }
                }

                let drafts = inventory.drafts.filter { $0.status != "exported" }
                if !drafts.isEmpty {
                    SettingsGroup(title: model.t("s5.drafts")) {
                        ForEach(Array(drafts.enumerated()), id: \.element.id) { index, draft in
                            if index > 0 { SettingsDivider() }
                            SettingsNavRow(label: draft.name.isEmpty ? draft.rootTask : draft.name,
                                           value: model.t("s5." + draft.status)) { sheet = .preview(draft.id) }
                        }
                    }
                }
                if !inventory.exports.isEmpty {
                    SettingsGroup(title: model.t("s5.exports")) {
                        ForEach(Array(inventory.exports.enumerated()), id: \.element.id) { index, export in
                            if index > 0 { SettingsDivider() }
                            ExportActions(row: export, inventory: inventory) { sheet = .preview($0) } remove: {
                                deleteExport = true; deleteID = export.id
                            }
                            .padding(.horizontal, 16)
                            .padding(.vertical, 10)
                        }
                    }
                }
            }
        }
        .task(id: model.activityRevision) { await load() }
        .dropDestination(for: URL.self) { urls, _ in
            guard model.canSend, let file = urls.first, file.isFileURL else { return false }
            Task { do { sheet = SkillSheet.staged(try await model.store.importPath(file.path)) } catch { self.error = model.errorText(error) } }
            return true
        }
        .sheet(item: $sheet, onDismiss: { Task { await load() } }) { item in
            ImportSheetHost(sheet: item)
        }
        .confirmationDialog(model.t("s5.deleteConfirm"), isPresented: Binding(get: {deleteID != nil}, set: {if !$0 {deleteID = nil}})) {
            if let id = deleteID {
                Button(model.t("s5.delete"), role: .destructive) {
                    Task { do {
                        if deleteExport { try await model.store.deleteExport(id: id) } else { try await model.store.deleteSkill(id: id) }
                        await load()
                    } catch { self.error = model.errorText(error) } }
                }
            }
        }
    }

    private func skillDetail(_ item: SkillItem) -> String {
        // 预置技能包的原始说明是给模型看的长英文，这里换成一句话。
        var parts = [item.origin == "builtin" ? model.t("skill.preset." + item.name) : item.description]
        if let pid = item.pluginId {
            parts.append(model.t("s5.fromPlugin").replacingOccurrences(of: "{name}", with: pluginNames[pid] ?? pid))
        }
        parts.append([model.t("skill.origin." + item.origin), model.t("import.drawer." + item.drawer),
                      item.hasScripts ? item.scriptLangs.joined(separator: ", ") : nil, item.lastUsedAt]
            .compactMap { $0 }.joined(separator: " · "))
        return parts.filter { !$0.isEmpty }.joined(separator: "\n")
    }

    private func load() async {
        guard model.canSend else { inventory = nil; return }
        do {
            let current = try await model.store.skills()
            let plugins = (try? await model.store.pluginsList(drawer: nil)) ?? []
            if !Task.isCancelled {
                inventory = current
                pluginNames = Dictionary(plugins.map { ($0.id, $0.name) }, uniquingKeysWith: { first, _ in first })
                error = ""
            }
        }
        catch { if !Task.isCancelled { self.error = model.errorText(error) } }
    }
}

private struct ExportActions: View {
    @Environment(AppModel.self) private var model
    let row: SkillExportRow
    let inventory: SkillInventory
    let preview: (String) -> Void
    let remove: () -> Void
    @UIState private var drawer = ""
    @UIState private var mode = ""
    var body: some View {
        VStack(alignment: .leading) {
            HStack {
                Text(row.name).bold()
                Text(row.exportedAt)
                if let id = row.draftId {
                    Button(model.t("s5.preview")) { preview(id) }
                        .buttonStyle(ToolbarPillButtonStyle())
                }
                Spacer()
                Button(model.t("s5.delete"), role: .destructive, action: remove)
                    .buttonStyle(ToolbarPillButtonStyle())
            }
            if row.canOpen {
                DrawerChoice(drawer: $drawer, required: true, allowBoth: true)
                let clash = inventory.items.contains { $0.name == row.name && $0.drawer == drawer }
                if clash { ClashChoice(mode: $mode) }
                Stage5Action(model.t("s5.install")) {
                    _ = try await model.store.installExport(id: row.id, drawer: drawer, onClash: clash ? mode : nil)
                }.disabled(drawer.isEmpty || (clash && mode.isEmpty))
            }
        }
    }
}

struct SkillDetailView: View {
    @Environment(AppModel.self) private var model
    @Environment(\.dismiss) private var dismiss
    let id: String
    @UIState private var detail: SkillDetail?
    @UIState private var error = ""
    var body: some View {
        VStack(alignment: .leading) {
            HStack { Text(detail?.skill.name ?? "").font(.system(size: 16, weight: .semibold)); Spacer(); Button(model.t("s5.close")) { dismiss() }.buttonStyle(ToolbarPillButtonStyle()) }
            ScrollView {
                VStack(alignment: .leading) {
                    if !error.isEmpty { Text(error) }
                    if let detail {
                        if detail.truncated { WorkspaceNotice(text: model.t("s5.truncated")) }
                        ForEach(detail.files.keys.sorted(), id: \.self) { path in
                            DisclosureGroup(path) {
                                Text(detail.files[path].flatMap { $0 } ?? model.t("s5.binary")).font(.body.monospaced()).textSelection(.enabled)
                            }
                        }
                        ForEach(Array(detail.uses.enumerated()), id: \.offset) { _, use in
                            Stage5Action((use.title ?? use.taskId) + " · " + use.tool + " · " + use.at) {
                                if let conversation = await model.conversation(for: use.taskId) {
                                    dismiss(); model.showSkillConversation(conversation)
                                }
                            }
                        }
                    }
                }.frame(maxWidth: .infinity, alignment: .leading)
            }
        }.padding().frame(width: 600, height: 500)
        .task { do { detail = try await model.store.skill(id: id) } catch { self.error = model.errorText(error) } }
    }
}
