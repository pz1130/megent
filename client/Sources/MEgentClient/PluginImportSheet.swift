import AppKit
import SwiftUI
import MEgentCore

func pluginSkipLine(_ why: String, _ translate: (String) -> String) -> String {
    let parts = why.split(separator: ":", maxSplits: 1, omittingEmptySubsequences: false).map(String.init)
    var line = translate(parts[0])
    if parts.count > 1 {
        line = line.replacingOccurrences(of: "{why}", with: parts[1])
    }
    let hint = translate("plugin.skip.hint")
    if hint != "plugin.skip.hint" {
        line += " " + hint
    }
    return line
}

private func fromLabel(_ from: String, _ translate: (String) -> String) -> String? {
    switch from {
    case "command": return translate("s5.fromCommand")
    case "agent": return translate("s5.fromAgent")
    case "guide": return translate("s5.fromGuide")
    default: return nil
    }
}

struct PluginImportSheet: View {
    @Environment(AppModel.self) private var model
    @Environment(\.dismiss) private var dismiss
    let id: String
    var embedded = false
    var onImported: ((String) -> Void)?
    @UIState private var drawer = ""
    @UIState private var report: PluginReport?
    @UIState private var skills = Set<String>()
    @UIState private var connectors = Set<String>()
    @UIState private var fills: [String: String] = [:]
    @UIState private var mode = ""
    @UIState private var error = ""
    @UIState private var installed: String?

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            if !embedded {
                HStack {
                    Text(model.t("s5.importPlugin")).font(.system(size: 16, weight: .semibold))
                    Spacer()
                    Button(model.t("s5.close")) { dismiss() }
                        .buttonStyle(ToolbarPillButtonStyle())
                }
            }
            if let installed {
                PluginDetailView(id: installed)
            } else {
                DrawerChoice(drawer: $drawer, required: true)
                if !error.isEmpty { WorkspaceNotice(text: error) }
                ScrollView {
                    VStack(alignment: .leading, spacing: 12) {
                        if let report { content(report) }
                    }.frame(maxWidth: .infinity, alignment: .leading)
                }
            }
        }
        .padding(embedded ? 0 : 24)
        .frame(maxWidth: .infinity, maxHeight: embedded ? nil : 640)
        .frame(width: embedded ? nil : 720)
        .task(id: drawer) { await load() }
    }

    @ViewBuilder private func content(_ report: PluginReport) -> some View {
        let info = report.plugin
        Text([info.name, info.version, info.author, model.t("s5.source." + info.source)].filter { !$0.isEmpty }.joined(separator: " · "))
            .font(.headline)
        Text(info.intro)
        if let readme = info.readme, !readme.isEmpty {
            DisclosureGroup(model.t("s5.readme")) {
                Text(readme).font(.body.monospaced()).textSelection(.enabled)
            }
        }
        WorkspaceNotice(text: model.t("s5.pluginUnofficial"))
        if let clash = report.clash {
            Text(model.t("s5.existingPlugin").replacingOccurrences(of: "{name}", with: clash.name))
            Picker(model.t("s5.clash"), selection: $mode) {
                Text(model.t("s5.choose")).tag("")
                Text(model.t("s5.replacePlugin")).tag("replace")
                Text(model.t("s5.keepBoth")).tag("keep_both")
            }
            if mode == "replace" && !report.removedOnReplace.isEmpty {
                ForEach(Array(report.removedOnReplace.enumerated()), id: \.offset) { _, item in
                    Text("\(item.name) · \(model.t("s5.action." + item.action))").font(.caption)
                }
            }
        }
        Text(model.t("s5.skillsToInstall")).font(.headline)
        ForEach(report.skills, id: \.key) { skill in
            Toggle(isOn: skillBinding(skill.key)) {
                VStack(alignment: .leading) {
                    Text(skill.name)
                    Text(skill.description).foregroundStyle(.secondary)
                    let tags = [fromLabel(skill.from, model.t), skill.deletedBefore ? model.t("s5.deletedBefore") : nil,
                                skill.dropped.isEmpty ? nil : model.t("s5.dropped").replacingOccurrences(of: "{text}", with: skill.dropped.joined(separator: "、"))]
                    if tags.contains(where: { $0 != nil }) {
                        Text(tags.compactMap { $0 }.joined(separator: " · ")).font(.caption)
                    }
                }
            }
        }
        Text(model.t("s5.connectorsToAdd")).font(.headline)
        ForEach(report.connectors, id: \.key) { item in
            VStack(alignment: .leading, spacing: 6) {
                Toggle(isOn: connectorBinding(item.key)) { Text(item.title.isEmpty ? item.name : item.title) }
                    .disabled(item.refused != nil)
                Text(connectorLine(item)).foregroundStyle(.secondary)
                if let refused = item.refused { Text(pluginSkipLine(refused, model.t)).foregroundStyle(.orange) }
                ForEach(item.slots, id: \.name) { slot in
                    SecureField(slot.name, text: Binding(get: { fills[slot.name, default: ""] }, set: { fills[slot.name] = $0 }))
                    if slot.requiredNow && connectors.contains(item.key) && (fills[slot.name] ?? "").isEmpty {
                        Text(model.t("s5.requiredMissing").replacingOccurrences(of: "{name}", with: slot.name)).foregroundStyle(.red)
                    }
                }
            }.padding(8).background(.quaternary.opacity(0.35), in: RoundedRectangle(cornerRadius: 8))
        }
        if !report.skipped.isEmpty {
            Text(model.t("s5.skipped")).font(.headline)
            ForEach(Array(report.skipped.enumerated()), id: \.offset) { _, item in
                Text("\(item.part)  \(pluginSkipLine(item.why, model.t))")
            }
        }
        if report.scriptsNote != nil || !report.suspicious.isEmpty || !report.mentions.isEmpty {
            Text(model.t("s5.watch")).font(.headline)
            if let note = report.scriptsNote { Text(note).padding(10).background(.orange.opacity(0.16)) }
            ForEach(Array(report.suspicious.enumerated()), id: \.offset) { _, item in
                Text([item.file, item.text, item.why].compactMap { $0 }.joined(separator: " · ")).foregroundStyle(.orange)
            }
            ForEach(Array(report.mentions.enumerated()), id: \.offset) { _, item in
                Text([item.file, item.kind, item.text, item.note].compactMap { $0 }.joined(separator: " · "))
            }
        }
        let missing = missingRequired(report)
        Stage5Action(model.t("s5.import")) {
            let sent = fills.filter { !$0.value.isEmpty }
            let pid = try await model.store.pluginConfirm(
                id: id, drawer: drawer, skills: report.skills.map(\.key).filter { skills.contains($0) },
                connectors: report.connectors.map(\.key).filter { connectors.contains($0) },
                fills: sent, onClash: mode.isEmpty ? nil : mode)
            if let onImported { onImported(pid) } else { installed = pid }
        }.disabled(!missing.isEmpty || (report.clash != nil && mode.isEmpty))
    }

    private func connectorLine(_ item: PluginReportConnector) -> String {
        var parts: [String] = []
        if item.kind == "remote" { parts.append(model.t("s5.remote")) }
        else if item.pluginProgram { parts.append(model.t("s5.pluginProgram")) }
        else { parts.append(model.t("s5.local")) }
        if let shared = item.sharedWith {
            parts.append(model.t("s5.sharedExisting").replacingOccurrences(of: "{name}", with: shared.title))
        }
        if let replace = item.replace { parts.append(model.t("s5.replace." + replace)) }
        if item.deletedBefore { parts.append(model.t("s5.deletedBefore")) }
        if let why = item.remoteWhy, !why.isEmpty { parts.append(why) }
        return parts.joined(separator: " · ")
    }

    private func missingRequired(_ report: PluginReport) -> [String] {
        report.connectors.filter { connectors.contains($0.key) }.flatMap { item in
            item.slots.filter { $0.requiredNow && (fills[$0.name] ?? "").isEmpty }.map(\.name)
        }
    }

    private func skillBinding(_ key: String) -> Binding<Bool> {
        Binding(get: { skills.contains(key) }, set: { on in
            if on { skills.insert(key) } else { skills.remove(key) }
        })
    }

    private func connectorBinding(_ key: String) -> Binding<Bool> {
        Binding(get: { connectors.contains(key) }, set: { on in
            if on { connectors.insert(key) } else { connectors.remove(key) }
        })
    }

    private func load() async {
        report = nil
        skills = []
        connectors = []
        mode = ""
        error = ""
        guard !drawer.isEmpty, installed == nil else { return }
        do {
            let loaded = try await model.store.pluginReport(id: id, drawer: drawer)
            guard !Task.isCancelled else { return }
            report = loaded
            skills = Set(loaded.skills.filter { !$0.deletedBefore }.map(\.key))
            connectors = Set(loaded.connectors.filter { !$0.deletedBefore && $0.refused == nil }.map(\.key))
        } catch {
            if !Task.isCancelled { self.error = model.errorText(error) }
        }
    }
}

struct PluginMarketSheet: View {
    @Environment(AppModel.self) private var model
    @Environment(\.dismiss) private var dismiss
    let id: String
    @UIState private var plugins: [MarketPlugin] = []
    @UIState private var picked = Set<String>()
    @UIState private var error = ""
    @UIState private var queue: [String] = []
    @UIState private var index = 0
    @UIState private var finished: String?

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            HStack { Text(model.t("s5.market")).font(.system(size: 16, weight: .semibold)); Spacer(); Button(model.t("s5.close")) { dismiss() }.buttonStyle(ToolbarPillButtonStyle()) }
            if !error.isEmpty { WorkspaceNotice(text: error) }
            if let finished {
                PluginDetailView(id: finished)
            } else if !queue.isEmpty {
                PluginImportSheet(id: queue[index], embedded: true, onImported: { pid in
                    if index + 1 < queue.count { index += 1 } else { finished = pid }
                })
            } else {
                ScrollView {
                    VStack(alignment: .leading, spacing: 8) {
                        ForEach(plugins, id: \.name) { item in
                            let blocked = item.sourceKind == "unsupported"
                            Toggle(isOn: Binding(get: { picked.contains(item.name) }, set: { on in
                                if on { picked.insert(item.name) } else { picked.remove(item.name) }
                            })) {
                                VStack(alignment: .leading) {
                                    Text(item.name).foregroundStyle(blocked ? .secondary : .primary)
                                    Text(item.description).foregroundStyle(.secondary)
                                    if blocked {
                                        Text(item.why.map { model.t($0) } ?? model.t("plugin.market.unsupported_source")).foregroundStyle(.secondary)
                                    }
                                }
                            }.disabled(blocked)
                        }
                    }
                }
                Stage5Action(model.t("s5.import")) {
                    var ids: [String] = []
                    for name in plugins.map(\.name) where picked.contains(name) {
                        ids.append(try await model.store.pluginMarketPick(id: id, name: name))
                    }
                    queue = ids
                    index = 0
                }.disabled(picked.isEmpty)
            }
        }.padding(24).frame(width: 720, height: 640)
        .task {
            do { plugins = try await model.store.pluginMarket(id: id) }
            catch { if !Task.isCancelled { self.error = model.errorText(error) } }
        }
    }
}
