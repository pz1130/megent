import AppKit
import Foundation
import MEgentCore
import SwiftUI

struct ImportView: View {
    @Environment(AppModel.self) private var model
    @UIState private var selectedPersonaId: String
    @UIState private var inventory: Inventory?
    @UIState private var selected: Set<Int> = []
    @UIState private var mine: Set<Int> = []
    @UIState private var drawers: [Int: String] = [:]
    @UIState private var names = ""
    @UIState private var excludes = ""
    @UIState private var namesFilled = false      // 默认名字只自动填一次（设置可能比清单晚到）
    @UIState private var progressRun: String?
    @UIState private var findings: [ImportFinding] = []
    @UIState private var busy = false
    @UIState private var error: String?
    @UIState private var findingsError: String?

    init(initialPersona: String? = nil) {
        _selectedPersonaId = UIState(initialValue: initialPersona ?? "pe_me")
    }

    var body: some View {
        VStack(spacing: 0) {
            sheetHeader
            Rectangle().fill(WorkspaceStyle.line).frame(height: 0.75)

            if let error {
                HStack(spacing: 10) {
                    WorkspaceNotice(text: error)
                    if progressRun == nil && inventory == nil {
                        Button(model.t("import.retry")) { Task { await load() } }
                            .buttonStyle(ToolbarPillButtonStyle(active: true))
                            .disabled(!model.canSend || busy)
                    }
                }
                .padding(.horizontal, 22)
                .padding(.top, 14)
            }

            if model.quarantined {
                VStack(spacing: 12) {
                    WorkspaceIcon(symbol: "lock.shield", size: 46)
                    Text(model.t("conn.quarantine"))
                        .font(.system(size: 13.5))
                        .foregroundStyle(.secondary)
                }
                .frame(maxWidth: .infinity, maxHeight: .infinity)
            } else if let progressRun {
                progress(runId: progressRun)
            } else if let inventory {
                selectionForm(inventory)
            } else {
                VStack {
                    if busy { ProgressView() }
                }
                .frame(maxWidth: .infinity, maxHeight: .infinity)
            }
        }
        .frame(maxWidth: .infinity, maxHeight: .infinity)
        .background(WorkspaceStyle.canvas)
        .tint(WorkspaceStyle.tint)
        .onChange(of: model.settings) {
            if !namesFilled, names.isEmpty, inventory != nil {
                names = defaultNames(for: selectedPersonaId)
                namesFilled = !names.isEmpty
            }
        }
        .task(id: model.canSend) {
            // 刚打开时可能还没连上后台；连上以后、还没读到清单就再读一次
            guard model.canSend, inventory == nil, progressRun == nil else { return }
            await load()
        }
        .task(id: progressRun) {
            guard let runId = progressRun else { return }
            while !Task.isCancelled {
                if model.canSend {
                    await model.refreshHome()
                    await loadFindings(runId)
                }
                do { try await Task.sleep(for: .seconds(3)) } catch { return }
            }
        }
    }

    private var sheetHeader: some View {
        HStack(spacing: 12) {
            WorkspaceIcon(symbol: "tray.and.arrow.down", size: 36)
            VStack(alignment: .leading, spacing: 2) {
                HStack(spacing: 8) {
                    Text(model.t("import.title"))
                        .font(.system(size: 17, weight: .semibold))
                        .accessibilityAddTraits(.isHeader)
                    StatusPill(
                        text: model.t(progressRun != nil ? "import.step_progress" : "import.step_select")
                    )
                }
                Text(model.t("settings.imports_desc"))
                    .font(.system(size: 12.5))
                    .foregroundStyle(.secondary)
                    .featureHint()
            }
            Spacer()
            if busy { ProgressView().controlSize(.small) }
        }
        .padding(.horizontal, 22)
        .padding(.vertical, 16)
        .background(WorkspaceStyle.surface)
    }

    private func selectionForm(_ inventory: Inventory) -> some View {
        VStack(spacing: 0) {
            ScrollView {
                VStack(alignment: .leading, spacing: 22) {
                    foldersGroup(inventory)

                    if inventory.sources.isEmpty {
                        SettingsGroup(title: model.t("import.sources")) {
                            SettingsRow(label: model.t("import.no_sources"), detail: model.t("import.more"))
                        }
                    } else {
                        SettingsGroup(title: model.t("import.sources")) {
                            ForEach(Array(inventory.sources.enumerated()), id: \.element.id) { index, source in
                                if index > 0 { SettingsDivider() }
                                sourceRow(source)
                            }
                        }

                        SettingsGroup(title: model.t("import.options")) {
                            SettingsRow(label: model.t("import.persona")) {
                                PillDropdown(title: model.t("import.persona"), selection: Binding(
                                    get: { selectedPersonaId },
                                    set: { selectedPersonaId = $0; names = defaultNames(for: $0) }
                                ), options: model.personas.map { .init(id: $0.id, title: $0.name) }, width: 180)
                            }
                            SettingsDivider()
                            SettingsRow(label: model.t("import.names")) {
                                PillField(title: model.t("import.names"), text: $names, width: 260)
                            }
                            SettingsDivider()
                            VStack(alignment: .leading, spacing: 8) {
                                Text(model.t("import.excludes"))
                                    .font(.system(size: 13.5))
                                TextField(model.t("import.excludes"), text: $excludes,
                                          prompt: Text("~/Documents/private").foregroundStyle(.tertiary), axis: .vertical)
                                    .textFieldStyle(.plain)
                                    .labelsHidden()
                                    .font(.system(size: 13, design: .monospaced))
                                    .lineLimit(2...5)
                                    .padding(.horizontal, 12)
                                    .padding(.vertical, 8)
                                    .background(WorkspaceStyle.surfaceMuted, in: RoundedRectangle(cornerRadius: 10, style: .continuous))
                            }
                            .padding(.horizontal, 16)
                            .padding(.vertical, 10)
                        }
                    }
                }
                .frame(maxWidth: 720)
                .padding(.horizontal, 28)
                .padding(.vertical, 24)
                .frame(maxWidth: .infinity)
            }

            Rectangle().fill(WorkspaceStyle.line).frame(height: 0.75)

            HStack(spacing: 12) {
                let defaults = Set(inventory.sources.filter(\.defaultSelected).map(\.id))
                let totalKey = selected == defaults ? "import.total" : "import.default_total"
                if !inventory.sources.isEmpty {
                    VStack(alignment: .leading, spacing: 2) {
                        Text(String(format: model.t("import.selection_count"), selected.count))
                            .font(.system(size: 13, weight: .semibold))
                        Text(String(format: model.t(totalKey), inventory.totalEstimate))
                            .font(.system(size: 11.5))
                            .foregroundStyle(.secondary)
                    }
                }
                Spacer()
                if inventory.sources.isEmpty {
                    Button(model.t("import.refresh")) { Task { await load(preservingAuthors: true) } }
                        .buttonStyle(ToolbarPillButtonStyle())
                }
                Button(model.t("import.start")) { Task { await confirm(inventory) } }
                    .buttonStyle(PrimaryBrandButtonStyle())
                    .disabled(selected.isEmpty)
            }
            .padding(.horizontal, 22)
            .padding(.vertical, 14)
            .background(WorkspaceStyle.surface)
        }
        .disabled(busy || !model.canSend)
    }

    // ---- 要读的文件夹：默认的导入目录，加上你自己加的 ----

    private func foldersGroup(_ inventory: Inventory) -> some View {
        SettingsGroup(title: model.t("import.folders"), footer: model.t("import.folders_hint")) {
            SettingsRow(label: model.t("import.folder_default"), detail: importFolderPath) {
                Button(model.t("import.open")) { openFolder() }
                    .buttonStyle(ToolbarPillButtonStyle())
            }
            ForEach(inventory.folders) { folder in
                SettingsDivider()
                pickedFolderRow(folder, in: inventory)
            }
            SettingsDivider()
            SettingsLinkRow(title: model.t("import.add_folder"), icon: "plus", chevron: false) {
                addFolders(to: inventory)
            }
        }
    }

    private func pickedFolderRow(_ folder: ImportFolder, in inventory: Inventory) -> some View {
        VStack(alignment: .leading, spacing: 0) {
            SettingsRow(label: folder.path,
                        detail: folder.problem == nil ? String(format: model.t("import.files"), folder.fileCount) : nil) {
                Button(role: .destructive) {
                    Task { await saveFolders(inventory.folders.map(\.path).filter { $0 != folder.path }) }
                } label: {
                    Image(systemName: "trash")
                        .font(.system(size: 12, weight: .medium))
                        .frame(width: 26, height: 26)
                        .contentShape(.rect)
                }
                .buttonStyle(.plain)
                .foregroundStyle(.secondary)
                .help(model.t("settings.remove"))
                .accessibilityLabel("\(model.t("settings.remove")) · \(folder.path)")
            }
            .help(folder.path)

            if let problem = folderProblemText(folder, python: inventory.python) {
                HStack(spacing: 10) {
                    Text(problem)
                        .font(.system(size: 12))
                        .foregroundStyle(.red)
                        .frame(maxWidth: .infinity, alignment: .leading)
                        .textSelection(.enabled)
                    if folder.problem == "denied" {
                        Button(model.t("settings.folders.open_settings")) {
                            if let url = URL(string: "x-apple.systempreferences:com.apple.preference.security?Privacy_AllFiles") {
                                NSWorkspace.shared.open(url)
                            }
                        }
                        .buttonStyle(ToolbarPillButtonStyle())
                    }
                }
                .padding(.horizontal, 16)
                .padding(.bottom, 10)
            }
        }
    }

    private func folderProblemText(_ folder: ImportFolder, python: String?) -> String? {
        switch folder.problem {
        case "denied": String(format: model.t("settings.folders.denied"), python ?? "python3")
        case "missing": model.t("settings.folders.missing")
        case "not_dir": model.t("settings.folders.not_dir")
        default: nil
        }
    }

    private func addFolders(to inventory: Inventory) {
        let panel = NSOpenPanel()
        panel.canChooseDirectories = true
        panel.canChooseFiles = false
        panel.allowsMultipleSelection = true
        panel.prompt = model.t("import.add_folder_prompt")
        guard panel.runModal() == .OK else { return }
        var next = inventory.folders.map(\.path)
        for url in panel.urls where !next.contains(url.path) {
            next.append(url.path)
        }
        guard next.count > inventory.folders.count else { return }
        Task { await saveFolders(next) }
    }

    /// 整张表一起存；存好了重新盘点，已经做的选择（按来源名字）尽量留着。
    private func saveFolders(_ paths: [String]) async {
        guard !busy else { return }
        busy = true
        error = nil
        do {
            let result = try await model.call("import.set_folders", ["paths": .array(paths.map(JSONValue.string))])
            if result["ok"]?.boolValue != true {
                let texts = (result["problems"]?.arrayValue ?? []).compactMap { $0["text"]?.stringValue }
                error = texts.isEmpty ? model.t("import.folders_save_failed") : texts.joined(separator: "\n")
                busy = false
                return
            }
        } catch {
            self.error = model.errorText(error)
            busy = false
            return
        }
        busy = false
        await load(preservingAuthors: true, keepChoices: true)
    }

    private var importFolderPath: String {
        (URL(fileURLWithPath: MEgentPaths.home, isDirectory: true)
            .appendingPathComponent("import", isDirectory: true).path as NSString).abbreviatingWithTildeInPath
    }

    private func openFolder() {
        let folder = URL(fileURLWithPath: MEgentPaths.home, isDirectory: true)
            .appendingPathComponent("import", isDirectory: true)
        if !NSWorkspace.shared.open(folder) {
            error = model.t("import.open_failed")
        }
    }

    private func sourceRow(_ source: InventorySource) -> some View {
        let isSelected = selected.contains(source.id)
        var meta = [String(format: model.t("import.files"), source.fileCount),
                    ByteCountFormatter.string(fromByteCount: Int64(source.bytes), countStyle: .file)]
        if !source.blocks.isEmpty { meta.append(source.blocks.joined(separator: " · ")) }
        let detail = ([source.part, meta.joined(separator: " · "), source.unselectedReason]
            .compactMap { $0 }.filter { !$0.isEmpty }).joined(separator: "\n")

        return VStack(alignment: .leading, spacing: 0) {
            SettingsRow(label: source.name, detail: detail) {
                HStack(spacing: 10) {
                    StatusPill(text: String(format: model.t("import.estimate"), source.estimate), muted: !isSelected)
                    Toggle(model.t("import.selected"), isOn: flag(source.id, in: $selected))
                        .labelsHidden()
                        .toggleStyle(.switch)
                        .controlSize(.small)
                        .accessibilityLabel("\(model.t("import.selected")) · \(source.name)")
                }
            }
            if isSelected {
                SettingsDivider()
                SettingsRow(label: model.t("import.mine")) {
                    Toggle(model.t("import.mine"), isOn: flag(source.id, in: $mine))
                        .labelsHidden()
                        .toggleStyle(.switch)
                        .controlSize(.small)
                }
                .padding(.leading, 16)
                SettingsDivider()
                SettingsRow(label: model.t("import.drawer")) {
                    PillDropdown(title: model.t("import.drawer"), selection: Binding(
                        get: { drawers[source.id] ?? source.defaultDrawer },
                        set: { drawers[source.id] = $0 }
                    ), options: ["work", "personal"].map { .init(id: $0, title: model.t("import.drawer.\($0)")) }, width: 110)
                }
                .padding(.leading, 16)
            }
        }
    }

    private func flag(_ id: Int, in values: Binding<Set<Int>>) -> Binding<Bool> {
        Binding(get: { values.wrappedValue.contains(id) }, set: { enabled in
            if enabled { values.wrappedValue.insert(id) } else { values.wrappedValue.remove(id) }
        })
    }

    private func progress(runId: String) -> some View {
        let status = model.importStatus
        return ScrollView {
            VStack(alignment: .leading, spacing: 22) {
                SettingsGroup(title: nil, footer: model.t("import.progress_hint")) {
                    SettingsRow(label: status?.runId == runId ? (status?.text ?? "") : "") {
                        HStack(spacing: 10) {
                            ProgressView().controlSize(.small)
                            if status?.runId == runId, status?.state == "inventoried" {
                                Button(model.t("import.edit_selection")) {
                                    progressRun = nil
                                    Task { await load() }
                                }
                                .buttonStyle(ToolbarPillButtonStyle())
                                .disabled(!model.canSend || busy)
                            }
                        }
                    }
                }

                SettingsGroup(title: model.t("import.findings") + (findings.isEmpty ? "" : " · \(findings.count)")) {
                    if let findingsError {
                        SettingsRow(label: findingsError).foregroundStyle(.red)
                    } else if findings.isEmpty {
                        SettingsRow(label: model.t("import.no_findings")).foregroundStyle(.secondary)
                    }
                    ForEach(Array(findings.enumerated()), id: \.offset) { index, finding in
                        if index > 0 { SettingsDivider() }
                        SettingsRow(label: finding.path, detail: finding.location) {
                            StatusPill(text: model.t("import.finding." + finding.kind),
                                       inverted: finding.kind == "bank_card" || finding.kind == "cn_id")
                        }
                        .textSelection(.enabled)
                    }
                }
            }
            .frame(maxWidth: 720)
            .padding(.horizontal, 28)
            .padding(.vertical, 24)
            .frame(maxWidth: .infinity)
        }
    }

    private func load(preservingAuthors: Bool = false, keepChoices: Bool = false) async {
        guard !busy else { return }
        busy = true
        error = nil
        defer { busy = false }
        // 重新盘点后来源编号会变：按名字记下这次的选择，盘点完再套回去
        let previous = keepChoices ? self.inventory : nil
        let keptSelected = Set((previous?.sources ?? []).filter { selected.contains($0.id) }.map(\.name))
        let keptMine = Set((previous?.sources ?? []).filter { mine.contains($0.id) }.map(\.name))
        let keptDrawers = Dictionary((previous?.sources ?? []).compactMap { s in drawers[s.id].map { (s.name, $0) } },
                                     uniquingKeysWith: { a, _ in a })
        let knownNames = Set((previous?.sources ?? []).map(\.name))
        do {
            let result = try await model.call("import.inventory")
            guard let inventory = Inventory(result) else { throw ClientActionError(key: "import.invalid") }
            self.inventory = inventory
            selected = Set(inventory.sources.filter {
                knownNames.contains($0.name) ? keptSelected.contains($0.name) : $0.defaultSelected
            }.map(\.id))
            mine = Set(inventory.sources.filter { keptMine.contains($0.name) }.map(\.id))
            drawers = Dictionary(uniqueKeysWithValues: inventory.sources.map {
                ($0.id, keptDrawers[$0.name] ?? $0.defaultDrawer)
            })
            if !model.personas.isEmpty && !model.personas.contains(where: { $0.id == selectedPersonaId }) {
                selectedPersonaId = "pe_me"
            }
            if !preservingAuthors {
                names = defaultNames(for: selectedPersonaId)
                namesFilled = !names.isEmpty
            }
        } catch let rpc as RPCError where rpc.message == "import busy" {
            await showProgress(rpc)
        } catch {
            if !Task.isCancelled { self.error = model.errorText(error) }
        }
    }

    private func defaultNames(for personaId: String) -> String {
        if personaId == "pe_me" {
            return (model.settings["profile.names"]?.arrayValue ?? []).compactMap(\.stringValue).joined(separator: ", ")
        }
        return model.personas.first(where: { $0.id == personaId })?.name ?? ""
    }

    private func confirm(_ inventory: Inventory) async {
        guard !busy, !selected.isEmpty else { return }
        busy = true
        error = nil
        defer { busy = false }
        let aliases = names.split(whereSeparator: { $0 == "," || $0 == "，" })
            .map { $0.trimmingCharacters(in: .whitespacesAndNewlines) }.filter { !$0.isEmpty }
        guard aliases.count <= 20, aliases.allSatisfy({ $0.unicodeScalars.count <= 50 }) else {
            error = model.t("import.bad_names")
            return
        }
        let paths = excludes.components(separatedBy: .newlines)
            .map { $0.trimmingCharacters(in: .whitespaces) }.filter { !$0.isEmpty }
        let params: [String: JSONValue] = [
            "run_id": .string(inventory.runId),
            "selected": .array(selected.sorted().map { .int(Int64($0)) }),
            "mine": .array(mine.intersection(selected).sorted().map { .int(Int64($0)) }),
            "drawers": .object(Dictionary(uniqueKeysWithValues: drawers.filter { selected.contains($0.key) }
                .map { (String($0.key), .string($0.value)) })),
            "names": .array(aliases.map(JSONValue.string)),
            "extra_excludes": .array(paths.map(JSONValue.string)),
            "persona_id": .string(selectedPersonaId)
        ]
        do {
            _ = try await model.call("import.confirm", params)
            progressRun = inventory.runId
            await model.refreshHome()
        } catch let rpc as RPCError where rpc.message == "import busy" {
            await showProgress(rpc)
        } catch {
            self.error = model.errorText(error)
        }
    }

    private func showProgress(_ rpc: RPCError) async {
        await model.refreshHome()
        progressRun = rpc.data?["run_id"]?.stringValue ?? model.importStatus?.runId
        if progressRun == nil { error = model.t("import.busy") }
    }

    private func loadFindings(_ runId: String) async {
        do {
            let result = try await model.call("import.findings", ["run_id": .string(runId)])
            guard !Task.isCancelled else { return }
            findings = (result.arrayValue ?? []).compactMap(ImportFinding.init)
            findingsError = nil
        } catch {
            if !Task.isCancelled { findingsError = model.errorText(error) }
        }
    }
}
