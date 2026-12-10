import AppKit
import MEgentCore
import SwiftUI

/// Menu bar icon that shows whether the agent is using this Mac: plain when idle, an orange
/// capsule while the agent operates, a blue capsule after you take over. It lives in the main
/// app, so it goes away when MEgent quits (JC's choice).
struct MenuBarStatus: Scene {
    let model: AppModel

    var body: some Scene {
        MenuBarExtra {
            MenuBarMenu().environment(model)
        } label: {
            Image(nsImage: MenuBarIcon.image(for: MenuBarIcon.Tone(model)))
                .accessibilityLabel(MenuBarIcon.Tone(model).label(model))
        }
        .menuBarExtraStyle(.menu)
    }
}

enum MenuBarIcon {
    static let symbol = "cursorarrow.rays"

    enum Tone: Equatable {
        case idle, agent, human

        @MainActor init(_ model: AppModel) {
            guard model.canSend, let cs = model.computerStatus else { self = .idle; return }
            switch cs.state {
            case "held", "handing_back": self = .agent
            case "takeover": self = .human
            default: self = .idle
            }
        }

        @MainActor func label(_ model: AppModel) -> String {
            switch self {
            case .idle: model.t("menubar.idle")
            case .agent: model.t("home.computer.using").replacingOccurrences(of: "%@", with: model.computerStatus?.taskTitle ?? "")
            case .human: model.t("menubar.takeover")
            }
        }
    }

    /// Idle: a template symbol that follows the menu bar's light/dark look. Busy: a filled
    /// capsule with a white symbol, like the system's orange microphone indicator.
    static func image(for tone: Tone) -> NSImage {
        let config = NSImage.SymbolConfiguration(pointSize: 13, weight: .semibold)
        guard let glyph = NSImage(systemSymbolName: symbol, accessibilityDescription: "MEgent")?
            .withSymbolConfiguration(config) else { return NSImage() }
        if tone == .idle {
            glyph.isTemplate = true
            return glyph
        }
        let fill: NSColor = tone == .agent ? .systemOrange : .systemBlue
        let size = NSSize(width: 30, height: 18)
        let image = NSImage(size: size, flipped: false) { rect in
            fill.setFill()
            NSBezierPath(roundedRect: rect, xRadius: rect.height / 2, yRadius: rect.height / 2).fill()
            let white = glyph.withSymbolConfiguration(config.applying(.init(paletteColors: [.white]))) ?? glyph
            let g = white.size
            white.draw(in: NSRect(x: (rect.width - g.width) / 2, y: (rect.height - g.height) / 2,
                                  width: g.width, height: g.height))
            return true
        }
        image.isTemplate = false
        return image
    }
}

private struct MenuBarMenu: View {
    @Environment(AppModel.self) private var model
    @Environment(\.openWindow) private var openWindow

    var body: some View {
        let cs = model.computerStatus
        let title = cs?.taskTitle ?? cs?.taskId ?? ""
        if !model.connected {
            Text(model.t("menubar.offline"))
        } else if let cs, cs.state == "held" {
            Text(String(format: model.t("menubar.using"), title))
            Divider()
            Button(model.t("menubar.takeover")) { run { _ = await model.store.takeover(taskId: cs.taskId) } }
            stopButton(cs)
        } else if let cs, cs.state == "takeover" {
            Text(String(format: model.t("menubar.paused"), title))
            Divider()
            Button(model.t("menubar.handback")) {
                run {
                    if await model.store.handback(taskId: cs.taskId) == "computer.handback_still_active" {
                        alert(model.t("home.computer.still_active"))
                    }
                }
            }
            stopButton(cs)
        } else if let cs, cs.state == "handing_back" {
            Text(String(format: model.t("menubar.using"), title))
            Text(model.t("menubar.handing_back"))
            Divider()
            stopButton(cs)
        } else {
            Text(model.t("menubar.idle"))
        }
        Divider()
        Button(model.t("menubar.open")) {
            NSApp.activate(ignoringOtherApps: true)
            openWindow(id: "main")
        }
    }

    @ViewBuilder
    private func stopButton(_ cs: ComputerStatus) -> some View {
        if let taskId = cs.taskId {
            Button(model.t("menubar.stop")) {
                let name = cs.taskTitle ?? taskId
                NSApp.activate(ignoringOtherApps: true)
                let confirm = NSAlert()
                confirm.messageText = String(format: model.t("menubar.stop_confirm"), name)
                confirm.alertStyle = .warning
                confirm.addButton(withTitle: model.t("menubar.stop"))
                confirm.addButton(withTitle: model.t("common.cancel"))
                guard confirm.runModal() == .alertFirstButtonReturn else { return }
                run { _ = await model.store.stopTask(taskId) }
            }
        }
    }

    private func run(_ body: @escaping @MainActor () async -> Void) {
        Task { @MainActor in
            await body()
            await model.refreshHome()
        }
    }

    private func alert(_ text: String) {
        NSApp.activate(ignoringOtherApps: true)
        let a = NSAlert()
        a.messageText = text
        a.runModal()
    }
}
