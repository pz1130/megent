import AppKit
import SwiftUI
import MEgentCore

struct PluginDetailView: View {
    @Environment(AppModel.self) private var model
    @Environment(\.dismiss) private var dismiss
    let id: String
    @UIState private var detail: PluginDetail?
    @UIState private var connectorItems: [ConnectorItemV8] = []
    @UIState private var error = ""
    @UIState private var message = ""
    @UIState private var secrets: [String: String] = [:]
    @UIState private var preview: PluginDeletePreview?
    @UIState private var skillID: String?
    @UIState private var connectorID: String?

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            if !error.isEmpty { WorkspaceNotice(text: error) }
            if !message.isEmpty { Text(message) }
            if let detail {
                header(detail)
                steps(detail)
                lists(detail)
                deleteBlock
            } else {
                ProgressView()
            }
        }
        .task { await reload() }
        .sheet(item: Binding(get: { skillID.map(OpenID.init) }, set: { skillID = $0?.id })) { item in
            SkillDetailView(id: item.id)
        }
        .sheet(item: Binding(get: { connectorID.flatMap { cid in connectorItems.first { $0.id == cid } } }, set: { connectorID = $0?.id })) { item in
            ScrollView { ConnectorControls(item: item).padding(24) }.frame(width: 560, height: 480)
        }
    }

    private func header(_ detail: PluginDetail) -> some View {
        let plugin = detail.plugin
        let source = model.t("s5.source." + plugin.source)
        let drawer = model.t("import.drawer." + plugin.drawer)
        let meta = [plugin.version, source, drawer].filter { !$0.isEmpty }.joined(separator: " · ")
        return VStack(alignment: .leading, spacing: 6) {
            HStack {
                Text(plugin.name).font(.system(size: 16, weight: .semibold))
                Spacer()
                Stage5Toggle(value: plugin.enabled) { try await model.store.pluginSetEnabled(id: id, $0); await reload() }
            }
            Text(meta).foregroundStyle(.secondary)
        }
    }

    @ViewBuilder private func steps(_ detail: PluginDetail) -> some View {
        if !detail.nextSteps.isEmpty {
            Text(model.t("s5.nextSteps")).font(.headline)
            ForEach(Array(detail.nextSteps.enumerated()), id: \.offset) { _, step in
                stepRow(step)
            }
        }
    }

    @ViewBuilder private func lists(_ detail: PluginDetail) -> some View {
        let plugin = detail.plugin
        Text(model.t("s5.skills")).font(.headline)
        ForEach(detail.skills) { skill in
            Button(skill.name) { skillID = skill.id }
            if !skill.ownEnabled {
                Text(model.t("s5.offBefore")).font(.caption).foregroundStyle(.secondary)
            }
        }
        Text(model.t("s5.connectors")).font(.headline)
        ForEach(detail.connectors) { item in
            Button(item.title) { connectorID = item.id }
            Text(shareLine(item)).font(.caption).foregroundStyle(.secondary)
        }
        if !plugin.skipped.isEmpty {
            Text(model.t("s5.skipped")).font(.headline)
            ForEach(Array(plugin.skipped.enumerated()), id: \.offset) { _, item in
                Text(item.part + "  " + pluginSkipLine(item.why, model.t))
            }
        }
        if !plugin.deletedParts.isEmpty {
            Text(model.t("s5.deletedParts")).font(.headline)
            ForEach(Array(plugin.deletedParts.enumerated()), id: \.offset) { _, item in
                Text(item.name).foregroundStyle(.secondary)
            }
        }
    }

    @ViewBuilder private var deleteBlock: some View {
        if let preview {
            Text(model.t("s5.willRemove")).font(.headline)
            ForEach(preview.skills, id: \.self) { Text($0) }
            ForEach(preview.remove) { Text($0.title) }
            Text(model.t("s5.willKeep")).font(.headline)
            ForEach(preview.keep) { item in
                Text(item.title + " · " + model.t("s5.keep." + item.why))
            }
            HStack {
                Button(model.t("s5.deleteGroup"), role: .destructive) {
                    Task {
                        do { _ = try await model.store.pluginDelete(id: id); dismiss() }
                        catch { self.error = model.errorText(error) }
                    }
                }
                Button(model.t("common.cancel")) { self.preview = nil }
            }
        } else {
            Button(model.t("s5.deleteGroup"), role: .destructive) {
                Task {
                    do { preview = try await model.store.pluginDeletePreview(id: id) }
                    catch { self.error = model.errorText(error) }
                }
            }
        }
    }

    @ViewBuilder private func stepRow(_ step: PluginNextStep) -> some View {
        VStack(alignment: .leading, spacing: 6) {
            Text([step.title, model.t("connector.status." + step.state)].compactMap { $0 }.joined(separator: " · "))
            if step.state == "failed" || step.state == "error" {
                if let why = step.why, !why.isEmpty { Text(why).foregroundStyle(.red) }
                Text(model.t("s5.reimportReplace")).font(.caption)
            }
            if let cid = step.connectorId, step.state == "awaiting_login" || step.state == "login_expired" {
                Stage5Action(model.t("s5.goLogin")) {
                    switch try await model.store.login(id: cid, local: true) {
                    case .open(let url, let host):
                        message = model.t("connector.login_opening").replacingOccurrences(of: "{host}", with: host)
                        NSWorkspace.shared.open(url)
                    case .elsewhere: message = model.t("connector.login_elsewhere")
                    case .needsClient: message = model.t("connector.login_needs_client")
                    }
                }
            }
            if let cid = step.connectorId, step.state == "awaiting_secret" {
                let item = connectorItems.first { $0.id == cid }
                ForEach(item?.secrets ?? [], id: \.name) { secret in
                    HStack {
                        SecureField(secret.name, text: Binding(get: { secrets[secret.name, default: ""] }, set: { secrets[secret.name] = $0 }))
                        Stage5Action(model.t("settings.save")) {
                            _ = try await model.store.setConnectorSecretThrowing(id: cid, name: secret.name, value: secrets[secret.name] ?? "")
                            secrets[secret.name] = ""
                            await reload()
                        }.disabled((secrets[secret.name] ?? "").isEmpty)
                    }
                }
                ForEach(item?.headers ?? [], id: \.name) { header in
                    HStack {
                        SecureField(header.name, text: Binding(get: { secrets[header.name, default: ""] }, set: { secrets[header.name] = $0 }))
                        Stage5Action(model.t("settings.save")) {
                            _ = try await model.store.setConnectorSecretThrowing(id: cid, name: header.name, value: secrets[header.name] ?? "")
                            secrets[header.name] = ""
                            await reload()
                        }.disabled((secrets[header.name] ?? "").isEmpty)
                    }
                }
            }
            if step.state == "awaiting_tiers", let cid = step.connectorId {
                Button(model.t("s5.confirmTiers")) { connectorID = cid }
            }
        }
    }

    private func shareLine(_ item: PluginDetailConnector) -> String {
        if item.yours { return model.t("s5.yours") }
        if item.sharedWith.isEmpty { return model.t("connector.status." + item.state) }
        return model.t("s5.sharedWith").replacingOccurrences(of: "{name}", with: item.sharedWith.joined(separator: "、"))
    }

    private func reload() async {
        do {
            let loaded = try await model.store.pluginGet(id: id)
            let items = try await model.store.connectorsV8()
            guard !Task.isCancelled else { return }
            detail = loaded
            connectorItems = items
            error = ""
        } catch {
            if !Task.isCancelled { self.error = model.errorText(error) }
        }
    }
}

private struct OpenID: Identifiable {
    let id: String
}

struct PluginsList: View {
    @Environment(AppModel.self) private var model
    @UIState private var items: [PluginListItem] = []
    @UIState private var url = ""
    @UIState private var sheet: SkillSheet?
    @UIState private var error = ""

    var body: some View {
        VStack(alignment: .leading, spacing: 22) {
            if !error.isEmpty { WorkspaceNotice(text: error) }
            SettingsGroup(title: model.t("s5.importPlugin")) {
                SettingsRow(label: model.t("s5.importURL")) {
                    HStack(spacing: 8) {
                        PillField(title: model.t("s5.importURL"), text: $url, prompt: "https://…", width: 240)
                        Stage5Action(model.t("s5.fetch")) {
                            sheet = SkillSheet.staged(try await model.store.importURL(url))
                            url = ""
                        }.disabled(url.isEmpty)
                    }
                }
                SettingsDivider()
                SettingsLinkRow(title: model.t("s5.importFile"), icon: "folder", chevron: false) {
                    let panel = NSOpenPanel()
                    panel.canChooseDirectories = true
                    panel.canChooseFiles = true
                    panel.allowsMultipleSelection = false
                    panel.allowedContentTypes = [.zip, .folder]
                    guard panel.runModal() == .OK, let file = panel.url else { return }
                    Task {
                        do { sheet = SkillSheet.staged(try await model.store.importPath(file.path)) }
                        catch { self.error = model.errorText(error) }
                    }
                }
            }
            SettingsGroup(title: model.t("s5.plugins")) {
                if items.isEmpty {
                    SettingsRow(label: model.t("s5.noPlugins"))
                        .foregroundStyle(.secondary)
                }
                ForEach(Array(items.enumerated()), id: \.element.id) { index, item in
                    if index > 0 { SettingsDivider() }
                    SettingsRow(label: item.name, detail: [
                        item.version,
                        model.t("s5.source." + item.source),
                        model.t("import.drawer." + item.drawer),
                        model.t("s5.skillCount").replacingOccurrences(of: "{n}", with: String(item.skills)),
                        model.t("s5.connectorCount").replacingOccurrences(of: "{n}", with: String(item.connectors)),
                        item.pending > 0 ? model.t("s5.pending").replacingOccurrences(of: "{n}", with: String(item.pending)) : nil,
                    ].compactMap { $0 }.filter { !$0.isEmpty }.joined(separator: " · ")) {
                        HStack(spacing: 8) {
                            Stage5Toggle(value: item.enabled) { try await model.store.pluginSetEnabled(id: item.id, $0) }
                            Button { sheet = .pluginDetail(item.id) } label: {
                                Image(systemName: "chevron.right").font(.system(size: 11, weight: .semibold))
                                    .foregroundStyle(.tertiary).frame(width: 24, height: 24).contentShape(.rect)
                            }
                            .buttonStyle(.plain)
                            .help(model.t("s5.details")).accessibilityLabel(model.t("s5.details"))
                        }
                    }
                }
            }
        }
        .task(id: model.activityRevision) { await load() }
        .sheet(item: $sheet, onDismiss: { Task { await load() } }) { item in
            ImportSheetHost(sheet: item)
        }
    }

    private func load() async {
        guard model.canSend else { items = []; return }
        do {
            let loaded = try await model.store.pluginsList(drawer: nil)
            if !Task.isCancelled { items = loaded; error = "" }
        } catch {
            if !Task.isCancelled { self.error = model.errorText(error) }
        }
    }
}
