import AppKit
import Foundation
import MEgentCore
import SwiftUI
import UniformTypeIdentifiers

struct ComputerSettingsView: View {
    @Environment(AppModel.self) private var model
    @UIState private var enabled = false
    @UIState private var browser = "com.google.Chrome"
    @UIState private var browserMode = "isolated"
    @UIState private var browserSharing: BrowserSharing?
    @UIState private var apps: [ComputerApp] = []
    @UIState private var neverApps: Set<String> = []
    @UIState private var policyCommands: [[String]] = []
    @UIState private var errorMessage: String?
    @UIState private var copied = false
    @UIState private var busy = false
    /// Permissions the helper still lacks ("accessibility", "screen_recording", "input_monitoring").
    @UIState private var missingPerms: [String] = []

    private static let permOrder = ["accessibility", "screen_recording", "input_monitoring"]
    private static let permPanes = [
        "accessibility": "Privacy_Accessibility",
        "screen_recording": "Privacy_ScreenCapture",
        "input_monitoring": "Privacy_ListenEvent",
    ]

    private static let browsers: [(id: String, name: String)] = [
        ("com.google.Chrome", "Google Chrome"),
        ("com.google.Chrome.beta", "Google Chrome Beta"),
    ]

    private func t(_ key: String) -> String { model.t(key) }

    var body: some View {
        VStack(alignment: .leading, spacing: 22) {
            // 1. 总开关
            SettingsGroup(title: nil) {
                SettingsRow(label: t("settings.computer.enable"), error: errorMessage) {
                    Toggle(t("settings.computer.enable"), isOn: Binding(get: { enabled }, set: { toggleEnabled($0) }))
                        .labelsHidden()
                        .toggleStyle(.switch)
                        .controlSize(.small)
                }
                if !missingPerms.isEmpty {
                    SettingsDivider()
                    Text(t("settings.computer.perm_intro"))
                        .font(.system(size: 12))
                        .foregroundStyle(.secondary)
                        .fixedSize(horizontal: false, vertical: true)
                        .frame(maxWidth: .infinity, alignment: .leading)
                        .padding(.horizontal, 16)
                        .padding(.vertical, 10)
                    ForEach(missingPerms, id: \.self) { perm in
                        SettingsDivider()
                        SettingsRow(label: t("settings.computer.perm.\(perm)")) {
                            Button(t("settings.computer.perm_open")) { openPermissionPane(perm) }
                                .buttonStyle(ToolbarPillButtonStyle())
                        }
                    }
                }
            }
            .task(id: missingPerms.isEmpty) { await watchPermissions() }

            // 2. 浏览器：使用方式 + 哪个浏览器
            SettingsGroup(title: t("settings.computer.browser"),
                          footer: t(browserMode == "existing" ? "settings.computer.existing_hint" : "settings.computer.isolated_hint")
                              + "\n" + t("settings.computer.mode_change_hint")) {
                SettingsRow(label: t("settings.computer.mode")) {
                    PillDropdown(title: t("settings.computer.mode"),
                                 selection: Binding(get: { browserMode }, set: { switchMode($0) }),
                                 options: [.init(id: "isolated", title: t("settings.computer.mode_isolated")),
                                           .init(id: "existing", title: t("settings.computer.mode_existing"))],
                                 width: 190)
                }
                SettingsDivider()
                SettingsRow(label: t("settings.computer.browser_app")) {
                    PillDropdown(title: t("settings.computer.browser_app"),
                                 selection: Binding(get: { browser }, set: { switchBrowser($0) }),
                                 options: Self.browsers.map { .init(id: $0.id, title: $0.name) }, width: 190)
                }
            }

            if browserMode == "existing" {
                existingBrowserGroup
            }

            // 3. 允许使用的软件
            SettingsGroup(title: t("settings.computer.apps")) {
                if apps.isEmpty {
                    SettingsRow(label: t("settings.computer.apps_empty"))
                        .foregroundStyle(.secondary)
                    SettingsDivider()
                }
                ForEach(apps) { app in
                    SettingsRow(label: app.name, detail: app.bundleId) {
                        HStack(spacing: 8) {
                            PillDropdown(title: app.name, selection: Binding(
                                get: { drawerSelection(app.drawers) },
                                set: { updateAppDrawers(app.bundleId, choice: $0) }
                            ), options: [.init(id: "work", title: t("settings.computer.drawer_work")),
                                         .init(id: "personal", title: t("settings.computer.drawer_personal")),
                                         .init(id: "both", title: t("settings.computer.drawer_both"))], width: 110)
                            Button { removeApp(app.bundleId) } label: {
                                Image(systemName: "trash")
                                    .font(.system(size: 12, weight: .medium))
                                    .frame(width: 26, height: 26)
                                    .contentShape(.rect)
                            }
                            .buttonStyle(.plain)
                            .foregroundStyle(.secondary)
                            .help(t("settings.remove"))
                            .accessibilityLabel(t("settings.remove"))
                        }
                    }
                    SettingsDivider()
                }
                SettingsLinkRow(title: t("settings.computer.add_app"), icon: "plus", chevron: false) { pickApp() }
            }

            // 4. 浏览器管控设置命令
            if browserMode == "isolated" {
                SettingsGroup(title: t("settings.computer.policy"), footer: t("settings.computer.policy_hint")) {
                    if !policyCommands.isEmpty {
                        Text(formattedCommands)
                            .font(.system(size: 11.5, design: .monospaced))
                            .textSelection(.enabled)
                            .frame(maxWidth: .infinity, alignment: .leading)
                            .padding(.horizontal, 16)
                            .padding(.vertical, 12)
                        SettingsDivider()
                    }
                    SettingsLinkRow(title: t(copied ? "settings.computer.copied" : "settings.computer.copy"),
                                    icon: copied ? "checkmark" : "doc.on.doc", chevron: false) { copyPolicyCommands() }
                        .disabled(policyCommands.isEmpty)
                }
            }
        }
        .task { await reload() }
        // Coming back from Chrome (or another desktop) refreshes the window list by itself.
        .onReceive(NotificationCenter.default.publisher(for: NSApplication.didBecomeActiveNotification)) { _ in
            guard browserMode == "existing", !busy else { return }
            Task { await refreshWindows() }
        }
    }

    private var existingBrowserGroup: some View {
        SettingsGroup(title: t("settings.computer.share_window"), footer: t("settings.computer.share_footer")) {
            if let listing = browserSharing {
                if let shared = listing.shared {
                    SettingsRow(label: t("settings.computer.shared_now"),
                                detail: shared.visible ? nil : t("settings.computer.shared_hidden")) {
                        HStack(spacing: 10) {
                            Text(shared.title.isEmpty ? browserName : shared.title)
                                .font(.system(size: 13))
                                .foregroundStyle(.secondary)
                                .lineLimit(1)
                                .truncationMode(.middle)
                                .frame(maxWidth: 240, alignment: .trailing)
                            Button(t("settings.computer.unshare_window")) { changeSharing(selection: nil) }
                                .buttonStyle(ToolbarPillButtonStyle())
                                .disabled(busy)
                        }
                    }
                    SettingsDivider()
                }
                SettingsRow(label: t(listing.shared == nil ? "settings.computer.pick_window" : "settings.computer.change_window"),
                            detail: listing.windows.isEmpty
                                ? String(format: t("settings.computer.no_browser_windows"), browserName) : nil) {
                    if listing.windows.isEmpty {
                        emptyChoice(String(format: t("settings.computer.no_windows_short"), browserName))
                    } else {
                        PillDropdown(title: t("settings.computer.pick_window"),
                                     selection: Binding(get: { "" }, set: { id in
                                         if !id.isEmpty { changeSharing(selection: id) }
                                     }),
                                     options: [.init(id: "", title: t("settings.computer.select_window"))] + listing.windows.map {
                                         .init(id: $0.id, title: $0.title.isEmpty ? $0.bundleId : $0.title)
                                     }, width: 240)
                            .disabled(busy)
                    }
                }
                SettingsDivider()
            }
            SettingsLinkRow(title: t("settings.computer.refresh_windows"), icon: "arrow.clockwise", chevron: false) {
                Task { await refreshWindows() }
            }
            .disabled(busy)
        }
    }

    private var browserName: String {
        Self.browsers.first(where: { $0.id == browser })?.name ?? "Chrome"
    }

    /// Shown instead of an empty dropdown, so it is clear there is nothing to pick yet.
    private func emptyChoice(_ text: String) -> some View {
        Text(text)
            .font(.system(size: 13))
            .foregroundStyle(.secondary)
            .lineLimit(1)
    }

    private func refreshWindows() async {
        do {
            browserSharing = try await model.store.browserWindows()
        } catch { errorMessage = model.errorText(error) }
    }

    private func switchMode(_ mode: String) {
        guard !busy, mode != browserMode else { return }
        let previous = browserMode
        browserMode = mode
        busy = true; errorMessage = nil
        Task {
            defer { busy = false }
            do {
                enabled = try await model.store.setBrowserMode(mode)
                browserSharing = nil
                if mode == "existing" { await refreshWindows() }
                else { policyCommands = await model.store.policyCommands() }
                try await model.resyncNow()
            } catch {
                browserMode = previous
                errorMessage = model.errorText(error)
            }
        }
    }

    private func changeSharing(selection: String?) {
        busy = true; errorMessage = nil
        Task {
            defer { busy = false }
            do {
                try await model.store.shareBrowser(selectionId: selection)
                await reload()
                await model.refreshHome()
            } catch {
                errorMessage = model.errorText(error)
                await refreshWindows()
                if let status = await model.store.computerStatus() { enabled = status.enabled }
            }
        }
    }

    private var formattedCommands: String {
        policyCommands.map { args in
            args.map { a in
                a.contains(" ") || a.contains("*") ? "'\(a)'" : a
            }.joined(separator: " ")
        }.joined(separator: "\n")
    }

    private func reload() async {
        enabled = model.settings["computer.enabled"]?.boolValue ?? false
        browser = model.settings["computer.browser"]?.stringValue ?? "com.google.Chrome"
        apps = (model.settings["computer.apps"]?.arrayValue ?? []).compactMap(ComputerApp.init)
        if let st = await model.store.computerStatus() {
            enabled = st.enabled
            browserMode = st.browserMode
            neverApps = Set(st.never)
        }
        if browserMode == "isolated" { policyCommands = await model.store.policyCommands() }
        else { await refreshWindows() }
    }

    private func toggleEnabled(_ on: Bool) {
        guard !busy else { return }
        busy = true
        errorMessage = nil
        Task {
            do {
                enabled = try await model.store.enableComputer(on)
                missingPerms = []
                await model.refreshHome()
            } catch {
                enabled = !on
                handleEnableFailure(error)
            }
            busy = false
        }
    }

    /// Missing permissions get their own rows (and System Settings opens on the first one);
    /// anything else stays as the red error text.
    private func handleEnableFailure(_ error: Error) {
        let problems = (error as? RPCError)?.data?["problems"]?.arrayValue ?? []
        let keys = problems.compactMap { $0["key"]?.stringValue }
        let perms = Self.permOrder.filter { keys.contains("computer.perm_\($0)") }
        guard !perms.isEmpty else {
            errorMessage = model.errorText(error)
            return
        }
        // "Can't verify the browser capture" comes from missing permissions too; hide it until they are granted.
        let others = problems.filter {
            let key = $0["key"]?.stringValue ?? ""
            return !key.hasPrefix("computer.perm_") && key != "computer.capture_unavailable"
        }.compactMap { $0["what"]?.stringValue }
        errorMessage = others.isEmpty ? nil : others.joined(separator: "；")
        let firstTime = missingPerms.isEmpty
        missingPerms = perms
        if firstTime, let first = perms.first { openPermissionPane(first) }
    }

    private func openPermissionPane(_ perm: String) {
        guard let pane = Self.permPanes[perm],
              let url = URL(string: "x-apple.systempreferences:com.apple.preference.security?\(pane)") else { return }
        NSWorkspace.shared.open(url)
    }

    /// While permissions are missing, check every 2 seconds; once all are granted, switch on again.
    private func watchPermissions() async {
        guard !missingPerms.isEmpty else { return }
        while !Task.isCancelled {
            do { try await Task.sleep(for: .seconds(2)) } catch { return }
            guard let data = try? await model.call("computer.permissions"),
                  data["available"]?.boolValue == true else { continue }
            let still = Self.permOrder.filter { data[$0]?.boolValue == false }
            if still.isEmpty {
                missingPerms = []
                if !enabled { toggleEnabled(true) }
                return
            }
            if still != missingPerms { missingPerms = still }
        }
    }

    private func switchBrowser(_ bundleId: String) {
        guard !busy, bundleId != browser else { return }
        let previous = browser
        browser = bundleId
        busy = true
        errorMessage = nil
        Task {
            do {
                let res = try await model.store.setBrowser(bundleId)
                if !res.ok && !res.problems.isEmpty {
                    errorMessage = res.problems.joined(separator: "；")
                    enabled = false
                }
                if browserMode == "isolated" { policyCommands = await model.store.policyCommands() }
                else { await refreshWindows() }
                try await model.resyncNow()
            } catch {
                browser = previous
                errorMessage = model.errorText(error)
            }
            busy = false
        }
    }

    private func pickApp() {
        guard !busy else { return }
        let panel = NSOpenPanel()
        panel.directoryURL = URL(fileURLWithPath: "/Applications")
        panel.allowedContentTypes = [.applicationBundle]
        panel.allowsMultipleSelection = false
        panel.canChooseDirectories = false
        guard panel.runModal() == .OK, let url = panel.url else { return }
        guard let bundle = Bundle(url: url), let bid = bundle.bundleIdentifier, !bid.isEmpty else { return }
        if neverApps.contains(bid) {
            errorMessage = model.t("settings.computer.never_app")
            return
        }
        let name = (bundle.object(forInfoDictionaryKey: "CFBundleDisplayName") as? String)
            ?? (bundle.object(forInfoDictionaryKey: "CFBundleName") as? String)
            ?? url.deletingPathExtension().lastPathComponent
        guard !apps.contains(where: { $0.bundleId == bid }) else { return }
        var next = apps
        next.append(ComputerApp(bundleId: bid, name: name, drawers: ["work"]))
        saveApps(next)
    }

    private func drawerSelection(_ drawers: [String]) -> String {
        let s = Set(drawers)
        if s.contains("work") && s.contains("personal") { return "both" }
        return s.contains("personal") ? "personal" : "work"
    }

    private func updateAppDrawers(_ bundleId: String, choice: String) {
        let drawers: [String] = switch choice {
        case "both": ["work", "personal"]
        case "personal": ["personal"]
        default: ["work"]
        }
        var next = apps
        if let idx = next.firstIndex(where: { $0.bundleId == bundleId }) {
            next[idx].drawers = drawers
            saveApps(next)
        }
    }

    private func removeApp(_ bundleId: String) {
        saveApps(apps.filter { $0.bundleId != bundleId })
    }

    private func saveApps(_ next: [ComputerApp]) {
        busy = true
        errorMessage = nil
        Task {
            if await model.store.setComputerApps(next) {
                apps = next
            }
            busy = false
        }
    }

    private func copyPolicyCommands() {
        NSPasteboard.general.clearContents()
        NSPasteboard.general.setString(formattedCommands, forType: .string)
        copied = true
    }
}
