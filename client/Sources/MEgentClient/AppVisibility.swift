import AppKit
import Observation

/// Whether any ordinary window of the app can be seen right now: not closed, not minimized, not fully covered
/// by other windows, app not hidden. Decorative animations stop while nothing can be seen, so a MEgent sitting
/// behind other apps uses no CPU on drawing frames nobody looks at.
@MainActor @Observable
final class AppVisibility {
    static let shared = AppVisibility()

    private(set) var visible = true
    @ObservationIgnored private var observers: [NSObjectProtocol] = []

    private init() {
        let names: [Notification.Name] = [
            NSWindow.didChangeOcclusionStateNotification,
            NSWindow.didMiniaturizeNotification,
            NSWindow.didDeminiaturizeNotification,
            NSWindow.willCloseNotification,
            NSWindow.didBecomeKeyNotification,
            NSApplication.didHideNotification,
            NSApplication.didUnhideNotification,
        ]
        for name in names {
            observers.append(NotificationCenter.default.addObserver(forName: name, object: nil, queue: .main) { _ in
                // A closing window is still on screen when willClose arrives: look again once it is gone.
                Task { @MainActor in AppVisibility.shared.update() }
            })
        }
    }

    func update() {
        let now = !NSApp.isHidden && NSApp.windows.contains { window in
            // The menu bar item has its own always-visible window; only titled windows count.
            window.styleMask.contains(.titled) && window.isVisible && !window.isMiniaturized
                && window.occlusionState.contains(.visible)
        }
        if now != visible { visible = now }
    }
}
