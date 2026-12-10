import Foundation
import MEgentCore
import SwiftUI

struct ConnectorList: View {
    @Environment(AppModel.self) private var model
    @UIState private var items: [ConnectorItemV8]?
    @UIState private var secretInputs: [String: String] = [:]
    @UIState private var secretMessages: [String: String] = [:]
    @UIState private var busyIds: Set<String> = []
    @UIState private var errorMessage: String?
    @UIState private var confirmRemoveId: String?

    @UIState private var detailId: String?
    var onAdd: (() -> Void)? = nil

    var body: some View {
        VStack(alignment: .leading, spacing: 16) {
            if let errorMessage {
                WorkspaceNotice(text: errorMessage)
            }

            if !model.canSend {
                WorkspaceNotice(text: model.t(model.quarantined ? "conn.quarantine" : "conn.disconnected"))
            } else if let items {
                SettingsGroup(title: nil) {
                    if items.isEmpty {
                        SettingsRow(label: model.t("connectors.empty"))
                            .foregroundStyle(.secondary)
                        SettingsDivider()
                    }
                    ForEach(items) { item in
                        connectorRow(item)
                        SettingsDivider()
                    }
                    if let onAdd {
                        SettingsLinkRow(title: model.t("s5.addConnector"), icon: "plus", chevron: false, action: onAdd)
                    }
                }
            } else {
                ProgressView().controlSize(.small)
            }
        }
        .task(id: model.canSend ? model.activityRevision : -1) { await reload() }
        .sheet(isPresented: Binding(get: { detailId != nil }, set: { if !$0 { detailId = nil } })) {
            if let item = items?.first(where: { $0.id == detailId }) {
                SettingsDetailSheet(title: item.title) { connectorDetail(item) }
            }
        }
        .confirmationDialog(
            model.t("connectors.remove_confirm"),
            isPresented: Binding(get: { confirmRemoveId != nil }, set: { if !$0 { confirmRemoveId = nil } }),
            titleVisibility: .visible
        ) {
            if let cid = confirmRemoveId {
                Button(model.t("connectors.remove"), role: .destructive) {
                    confirmRemoveId = nil
                    detailId = nil
                    removeConnector(cid)
                }
                Button(model.t("common.cancel"), role: .cancel) { confirmRemoveId = nil }
            }
        }
    }

    private func statusLabel(_ item: ConnectorItemV8) -> String {
        let statusKey = "connector.status.\(item.state)"
        let localizedStatus = model.t(statusKey)
        return localizedStatus == statusKey ? item.status : localizedStatus
    }

    private func connectorRow(_ item: ConnectorItemV8) -> some View {
        SettingsRow(label: item.title,
                    detail: [model.t("import.drawer.\(item.drawer)"), statusLabel(item),
                             model.t(item.running ? "s5.running" : "s5.stopped")].joined(separator: " · ")) {
            HStack(spacing: 10) {
                Stage5Toggle(value: item.enabled) { try await model.store.setConnectorEnabled(id: item.id, $0) }
                Button { detailId = item.id } label: {
                    Image(systemName: "chevron.right")
                        .font(.system(size: 11, weight: .semibold))
                        .foregroundStyle(.tertiary)
                        .frame(width: 24, height: 24)
                        .contentShape(.rect)
                }
                .buttonStyle(.plain)
                .help(model.t("s5.details"))
                .accessibilityLabel(model.t("s5.details"))
            }
        }
    }

    private func connectorDetail(_ item: ConnectorItemV8) -> some View {
        VStack(alignment: .leading, spacing: 14) {
            HStack(spacing: 8) {
                StatusPill(text: model.t("import.drawer.\(item.drawer)"), muted: true)
                StatusPill(text: statusLabel(item), muted: item.status != "authorized")
                Spacer()
            }
            Text([item.plugins.flatMap { $0.isEmpty ? nil : model.t("s5.fromPlugin")
                        .replacingOccurrences(of: "{name}", with: $0.map(\.name).joined(separator: "、")) },
                  model.t("connector.origin." + item.origin),
                  model.t("connector.by." + item.addedBy).replacingOccurrences(of: "{task}", with: item.taskId ?? ""),
                  item.lastCalledAt].compactMap { $0 }.joined(separator: " · "))
                .font(.system(size: 12))
                .foregroundStyle(.secondary)
            Text("\(item.name) · \(item.source) · \(item.package) \(item.version)")
                .font(.system(size: 12))
                .foregroundStyle(.secondary)

            ConnectorControls(item: item)
            if !item.secrets.isEmpty {
                VStack(alignment: .leading, spacing: 10) {
                    Text(model.t("connectors.secrets"))
                        .font(.system(size: 12.5, weight: .semibold))
                    ForEach(item.secrets, id: \.name) { sec in
                        secretRow(connector: item, secret: sec)
                    }
                }
            }
            if !item.functions.isEmpty {
                VStack(alignment: .leading, spacing: 10) {
                    Text(model.t("connectors.functions"))
                        .font(.system(size: 12.5, weight: .semibold))
                    ForEach(item.functions, id: \.name) { fn in
                        functionRow(connector: item, fn: fn)
                    }
                }
            }
            Button(role: .destructive) { confirmRemoveId = item.id } label: {
                Label(model.t("connectors.remove"), systemImage: "trash")
            }
            .buttonStyle(ToolbarPillButtonStyle())
            .disabled(busyIds.contains(item.id))
        }
    }

    private func secretRow(connector: ConnectorItemV8, secret: ConnectorSecretV8) -> some View {
        let key = "\(connector.id)::\(secret.name)"
        let binding = Binding<String>(
            get: { secretInputs[key, default: ""] },
            set: { secretInputs[key] = $0 }
        )
        return VStack(alignment: .leading, spacing: 6) {
            HStack(spacing: 8) {
                Text(secret.name)
                    .font(.system(size: 12.5, design: .monospaced))
                if secret.required {
                    Text(model.t("connectors.secret_required"))
                        .font(.system(size: 11))
                        .foregroundStyle(.secondary)
                }
                Spacer()
                if secret.filled {
                    StatusPill(text: model.t("connectors.secret_filled"), icon: "checkmark.seal.fill", muted: true)
                }
            }
            if !secret.description.isEmpty {
                Text(secret.description)
                    .font(.system(size: 11.5))
                    .foregroundStyle(.secondary)
            }
            HStack(spacing: 8) {
                SettingsInput(
                    title: secret.name,
                    text: binding,
                    prompt: secret.filled ? model.t("connectors.secret_filled") : nil,
                    secure: true
                )
                Button(model.t("settings.save")) {
                    saveSecret(connectorId: connector.id, name: secret.name, key: key)
                }
                .buttonStyle(ToolbarPillButtonStyle())
                .disabled(binding.wrappedValue.isEmpty || busyIds.contains(key))
            }
            if let msg = secretMessages[key] {
                WorkspaceNotice(text: msg, icon: "key.slash")
            }
        }
        .padding(10)
        .background(WorkspaceStyle.canvas, in: RoundedRectangle(cornerRadius: 10))
    }

    private func functionRow(connector: ConnectorItemV8, fn: ConnectorFunctionV8) -> some View {
        let activeTier = fn.tier ?? fn.suggestedTier
        return HStack(alignment: .center, spacing: 10) {
            VStack(alignment: .leading, spacing: 2) {
                Text(fn.name)
                    .font(.system(size: 12.5, weight: .medium))
                Text(model.t("s5.suggested") + " " + String(fn.suggestedTier)).font(.caption)
                if !fn.description.isEmpty {
                    Text(fn.description)
                        .font(.system(size: 11.5))
                        .foregroundStyle(.secondary)
                }
            }
            .frame(maxWidth: .infinity, alignment: .leading)

            HStack(spacing: 4) {
                Stage5Toggle(value: fn.enabled) { try await model.store.setFunctionEnabled(id: connector.id, function: fn.name, $0) }.disabled(fn.payment)
                if fn.payment { Text(model.t("s5.closed")) }
                ForEach([1, 2, 3], id: \.self) { tier in
                    let allowed = tier >= fn.floor
                    let selected = activeTier == tier
                    Button {
                        setTier(connectorId: connector.id, function: fn.name, tier: tier)
                    } label: {
                        Text(model.t("connectors.tier.\(tier)"))
                            .font(.system(size: 11.5, weight: selected ? .semibold : .regular))
                            .padding(.horizontal, 8)
                            .padding(.vertical, 4)
                            .background(
                                selected ? WorkspaceStyle.ink : WorkspaceStyle.surfaceMuted,
                                in: RoundedRectangle(cornerRadius: 7)
                            )
                            .foregroundStyle(selected ? WorkspaceStyle.onInk : .primary)
                    }
                    .buttonStyle(.plain)
                    .disabled(fn.payment || !allowed || busyIds.contains("\(connector.id)::\(fn.name)"))
                    .opacity(allowed ? 1 : 0.35)
                }
            }
        }
        .padding(.vertical, 4)
    }

    private func reload() async {
        guard model.canSend else { items = nil; return }
        let fetched: [ConnectorItemV8]
        do { fetched = try await model.store.connectorsV8() } catch { errorMessage = model.errorText(error); return }
        guard !Task.isCancelled, model.canSend else { return }
        items = fetched
    }

    private func saveSecret(connectorId: String, name: String, key: String) {
        let value = secretInputs[key, default: ""]
        guard !value.isEmpty else { return }
        busyIds.insert(key)
        secretMessages[key] = nil
        Task {
            defer { busyIds.remove(key) }
            do {
                let res = try await model.store.setConnectorSecretThrowing(id: connectorId, name: name, value: value)
                if res.ok {
                    secretInputs[key] = ""
                }
                await reload()
                await model.refreshHome()
            } catch let rpc as RPCError {
                switch rpc.message {
                case "keychain pending": secretMessages[key] = model.t("settings.key_pending")
                case "keychain locked": secretMessages[key] = model.t("settings.key_locked")
                default: secretMessages[key] = rpc.message
                }
            } catch {
                secretMessages[key] = model.errorText(error)
            }
        }
    }

    private func setTier(connectorId: String, function: String, tier: Int) {
        let busyKey = "\(connectorId)::\(function)"
        busyIds.insert(busyKey)
        errorMessage = nil
        Task {
            defer { busyIds.remove(busyKey) }
            let ok = await model.store.setConnectorTier(id: connectorId, function: function, tier: tier)
            if !ok { errorMessage = model.t("action.failed") }
            await reload()
        }
    }

    private func removeConnector(_ id: String) {
        busyIds.insert(id)
        errorMessage = nil
        Task {
            defer { busyIds.remove(id) }
            if !(await model.store.removeConnector(id)) { errorMessage = model.t("action.failed") }
            await reload()
            await model.refreshHome()
        }
    }
}

struct Stage5Action: View {
    @Environment(AppModel.self) private var model
    let title: String
    let action: () async throws -> Void
    @UIState private var busy = false
    @UIState private var error: String?
    init(_ title: String, action: @escaping () async throws -> Void) {
        self.title = title
        self.action = action
    }
    var body: some View {
        Button(title) {
            busy = true
            Task {
                defer { busy = false }
                do { try await action() } catch { self.error = model.errorText(error) }
            }
        }
        .buttonStyle(ToolbarPillButtonStyle())
        .disabled(busy || !model.canSend)
        .alert(model.t("action.failed"), isPresented: Binding(get: { error != nil }, set: { if !$0 { error = nil } })) {
            Button("OK") { error = nil }
        } message: { Text(error ?? "") }
    }
}

struct Stage5Toggle: View {
    @Environment(AppModel.self) private var model
    let value: Bool
    let change: (Bool) async throws -> Void
    @UIState private var busy = false
    @UIState private var error: String?
    var body: some View {
        Toggle(model.t("s5.enabled"), isOn: Binding(get: { value }, set: { next in
            busy = true
            Task {
                defer { busy = false }
                do { try await change(next); await model.refreshHome() } catch { self.error = model.errorText(error) }
            }
        })).labelsHidden().toggleStyle(.switch).controlSize(.small).disabled(busy || !model.canSend)
        if let error { Text(error).foregroundStyle(.red) }
    }
}

struct DrawerChoice: View {
    @Environment(AppModel.self) private var model
    @Binding var drawer: String
    var required = false
    /// 技能包可以两个抽屉都用；插件、连接器不行。
    var allowBoth = false
    var body: some View {
        HStack(spacing: 10) {
            Text(model.t("s5.drawer")).font(.system(size: 13))
            PillDropdown(title: model.t("s5.drawer"), selection: $drawer,
                         options: (required ? [.init(id: "", title: model.t("s5.choose"))] : [])
                            + (allowBoth ? ["both", "work", "personal"] : ["work", "personal"])
                                .map { .init(id: $0, title: model.t("import.drawer." + $0)) },
                         width: allowBoth ? 160 : 130)
            Spacer(minLength: 0)
        }
    }
}

struct SkillsConnectorsView: View {
    @Environment(AppModel.self) private var model
    @UIState private var pane = "connectors"
    @UIState private var adding = false
    var body: some View {
        VStack(alignment: .leading, spacing: 16) {
            PillSegmented(
                selection: $pane,
                options: [
                    ("connectors", model.t("s5.connectors")),
                    ("skills", model.t("s5.skills")),
                    ("plugins", model.t("s5.plugins")),
                ]
            )
            if pane == "skills" { SkillsList() }
            else if pane == "plugins" { PluginsList() }
            else { ConnectorList(onAdd: model.canSend ? { adding = true } : nil) }
        }.sheet(isPresented: $adding) { ConnectorAddSheet() }
    }
}

struct ConnectorControls: View {
    @Environment(AppModel.self) private var model
    let item: ConnectorItemV8
    @UIState private var events: [ConnectorEvent] = []
    @UIState private var message = ""
    @UIState private var needsClient = false
    @UIState private var clientId = ""
    @UIState private var secret = ""
    @UIState private var headers: [String: String] = [:]
    @UIState private var loginURL: URL?
    var body: some View {
        VStack(alignment: .leading, spacing: 8) {
            if let url = item.url { Text(url).textSelection(.enabled) }
            if let paste = item.pasteView, let data = try? JSONEncoder().encode(paste) {
                Text(String(decoding: data, as: UTF8.self)).font(.caption.monospaced()).textSelection(.enabled)
            }
            if item.unofficial { WorkspaceNotice(text: model.t("connector.unofficial_warning")) }
            if let err = item.lastError { Text(err).foregroundStyle(.red) }
            ForEach(item.headers, id: \.name) { header in
                HStack {
                    SecureField(header.name, text: Binding(get: {headers[header.name] ?? ""}, set: {headers[header.name] = $0}))
                    Stage5Action(model.t("settings.save")) {
                        _ = try await model.store.setConnectorSecretThrowing(id: item.id, name: header.name, value: headers[header.name] ?? "")
                        headers[header.name] = nil
                    }.disabled(headers[header.name, default: ""].isEmpty)
                }
            }
            if item.state == "awaiting_tiers" {
                Stage5Action(model.t("s5.confirmTiers")) {
                    let pairs = item.functions.filter { !$0.payment }.map { ($0.name, max($0.floor, $0.tier ?? $0.suggestedTier)) }
                    try await model.store.confirmTiers(id: item.id, tiers: Dictionary(uniqueKeysWithValues: pairs))
                }
            }
            if item.state == "error" { Stage5Action(model.t("s5.reprobe")) { _ = try await model.store.reprobe(id: item.id) } }
            if item.auth == "oauth" {
                if needsClient {
                    Text(model.t("connector.login_needs_client"))
                    TextField("Client ID", text: $clientId)
                    SecureField("Client secret", text: $secret)
                }
                HStack {
                    Stage5Action(model.t("s5.login")) {
                        switch try await model.store.login(id: item.id, local: true, clientId: clientId.isEmpty ? nil : clientId, clientSecret: secret.isEmpty ? nil : secret) {
                        case .open(let url, let host):
                            message = model.t("connector.login_opening").replacingOccurrences(of: "{host}", with: host)
                            loginURL = url
                            secret = ""
                        case .elsewhere: message = model.t("connector.login_elsewhere")
                        case .needsClient: needsClient = true
                        }
                    }
                    Stage5Action(model.t("s5.logout")) { try await model.store.logout(id: item.id) }
                }
            }
            if !message.isEmpty { Text(message) }
            if let url = loginURL {
                Button(model.t("s5.open")) { NSWorkspace.shared.open(url); loginURL = nil }
                    .buttonStyle(ToolbarPillButtonStyle())
            }
            DisclosureGroup(model.t("s5.events")) {
                VStack(alignment: .leading) {
                    ForEach(Array(events.enumerated()), id: \.offset) { _, e in Text("\(e.at) · \(e.by) · \(e.event)") }
                }
            }.task(id: model.activityRevision) {
                do { events = try await model.store.connectorEvents(id: item.id) } catch { message = model.errorText(error) }
            }
        }
    }
}
