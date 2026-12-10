import SwiftUI
import MEgentCore

struct ConnectorAddSheet: View {
    @Environment(AppModel.self) private var model
    @Environment(\.dismiss) private var dismiss
    @UIState private var tab = "registry"
    @UIState private var drawer = "work"
    @UIState private var query = ""
    @UIState private var hits: [RegistryHit] = []
    @UIState private var config = ""
    @UIState private var pasteID = ""
    @UIState private var pasted: [PastedItemView] = []
    @UIState private var mark: [Int: Set<Int>] = [:]
    @UIState private var unmark: [Int: Set<String>] = [:]
    @UIState private var url = ""
    @UIState private var name = ""
    @UIState private var addedItems = Set<Int>()

    private func t(_ key: String) -> String { model.t(key) }

    var body: some View {
        VStack(alignment: .leading, spacing: 16) {
            HStack {
                Text(t("s5.addConnector"))
                    .font(.system(size: 16, weight: .semibold))
                    .accessibilityAddTraits(.isHeader)
                Spacer()
                Button(t("s5.close")) { dismiss() }
                    .keyboardShortcut(.cancelAction)
                    .buttonStyle(ToolbarPillButtonStyle())
            }
            PillSegmented(selection: $tab, options: ["registry", "pasted", "url"].map { ($0, t("connector.origin." + $0)) })
            SettingsGroup(title: nil) {
                SettingsRow(label: t("s5.drawer")) {
                    PillDropdown(title: t("s5.drawer"), selection: $drawer,
                                 options: ["work", "personal"].map { .init(id: $0, title: t("import.drawer." + $0)) },
                                 width: 120)
                }
            }
            ScrollView {
                VStack(alignment: .leading, spacing: 16) {
                    switch tab {
                    case "registry": registryPane
                    case "pasted": pastedPane
                    default: urlPane
                    }
                }
                .frame(maxWidth: .infinity, alignment: .leading)
            }
            .scrollBounceBehavior(.basedOnSize)
        }
        .padding(24)
        .frame(width: 600, height: 570)
        .background(WorkspaceStyle.canvas)
    }

    private var registryPane: some View {
        SettingsGroup(title: nil) {
            SettingsRow(label: t("s5.search")) {
                HStack(spacing: 8) {
                    PillField(title: t("s5.search"), text: $query, width: 260)
                    Stage5Action(t("s5.search")) { hits = try await model.store.registrySearch(query) }
                }
            }
            ForEach(hits, id: \.name) { hit in
                SettingsDivider()
                SettingsRow(label: hit.title, detail: hit.description) {
                    Stage5Action(t("s5.add")) {
                        _ = try await model.store.addFromRegistry(name: hit.name, version: hit.version, drawer: drawer)
                        dismiss()
                    }
                }
            }
        }
    }

    private var pastedPane: some View {
        VStack(alignment: .leading, spacing: 16) {
            SettingsGroup(title: nil) {
                TextEditor(text: $config)
                    .font(.system(size: 12.5, design: .monospaced))
                    .scrollContentBackground(.hidden)
                    .frame(minHeight: 110)
                    .padding(10)
                SettingsDivider()
                HStack {
                    Spacer()
                    Stage5Action(t("s5.parse")) {
                        (pasteID, pasted) = try await model.store.pasteParse(config)
                        config = ""; mark = [:]; unmark = [:]; addedItems = []
                    }.disabled(config.isEmpty)
                }
                .padding(.horizontal, 16)
                .padding(.vertical, 8)
            }
            ForEach(Array(pasted.enumerated()), id: \.offset) { index, item in
                SettingsGroup(title: item.name) {
                    SettingsRow(label: [item.bin, item.package, item.url].compactMap { $0 }.joined(separator: " "),
                                error: refusalText(item)) {
                        Stage5Action(t("s5.add")) {
                            _ = try await model.store.pasteAdd(pasteId: pasteID, index: index, drawer: drawer,
                                markArgs: Array(mark[index, default: []]), unmark: Array(unmark[index, default: []]))
                            addedItems.insert(index)
                            if pasted.indices.allSatisfy({ addedItems.contains($0) || pasted[$0].refused != nil }) { dismiss() }
                        }.disabled(item.refused != nil || addedItems.contains(index))
                    }
                    ForEach(Array(item.argv.enumerated()), id: \.offset) { i, arg in
                        SettingsDivider()
                        SettingsRow(label: arg, detail: t("s5.markSecret")) {
                            Toggle(t("s5.markSecret"), isOn: Binding(get: { mark[index, default: []].contains(i) }, set: {
                                if $0 { mark[index, default: []].insert(i) } else { mark[index]?.remove(i) }
                            }))
                            .labelsHidden().toggleStyle(.switch).controlSize(.small)
                        }
                    }
                    ForEach(item.secrets, id: \.ref) { sec in
                        SettingsDivider()
                        SettingsRow(label: sec.label, detail: sec.masked) {
                            if ["arg", "url"].contains(sec.where) {
                                HStack(spacing: 6) {
                                    Text(t("s5.unmark")).font(.system(size: 12)).foregroundStyle(.secondary)
                                    Toggle(t("s5.unmark"), isOn: Binding(get: { unmark[index, default: []].contains(sec.ref) }, set: {
                                        if $0 { unmark[index, default: []].insert(sec.ref) } else { unmark[index]?.remove(sec.ref) }
                                    }))
                                    .labelsHidden().toggleStyle(.switch).controlSize(.small)
                                }
                            }
                        }
                    }
                    ForEach(item.warnings, id: \.self) { warning in
                        SettingsDivider()
                        SettingsRow(label: t(warning)).foregroundStyle(.orange)
                    }
                }
            }
        }
    }

    private func refusalText(_ item: PastedItemView) -> String? {
        guard let refusal = item.refused else { return nil }
        return refusal.params.reduce(t(refusal.key)) { text, param in
            text.replacingOccurrences(of: "{" + param.key + "}", with: param.value.stringValue ?? param.value.intValue.map(String.init) ?? "")
        }
    }

    private var urlPane: some View {
        let localOnly = URL(string: url)?.host.map { ["localhost", "127.0.0.1", "[::1]"].contains($0) } ?? false
        return SettingsGroup(title: nil) {
            SettingsRow(label: "URL", detail: localOnly ? t("s5.localOnly") : nil) {
                PillField(title: "URL", text: $url, prompt: "https://…", width: 300)
            }
            SettingsDivider()
            SettingsRow(label: t("s5.optionalName")) {
                PillField(title: t("s5.optionalName"), text: $name, width: 300)
            }
            SettingsDivider()
            HStack {
                Spacer()
                Stage5Action(t("s5.add")) {
                    _ = try await model.store.remoteAdd(url: url, name: name.isEmpty ? nil : name, drawer: drawer)
                    dismiss()
                }.disabled(url.isEmpty)
            }
            .padding(.horizontal, 16)
            .padding(.vertical, 8)
        }
    }
}
