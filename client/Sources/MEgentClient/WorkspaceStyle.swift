import AppKit
import Observation
import SwiftUI

struct WorkspaceBackgroundPreset: Identifiable, Equatable, Sendable {
    let id: String
    let labelKey: String
    let hex: String
    let swatchRGB: (Double, Double, Double)

    static func == (lhs: Self, rhs: Self) -> Bool {
        lhs.id == rhs.id && lhs.hex == rhs.hex
    }

    static let all: [WorkspaceBackgroundPreset] = [
        .init(id: "default", labelKey: "settings.bg.preset.default", hex: "", swatchRGB: (0.973, 0.973, 0.973)),
        .init(id: "silver", labelKey: "settings.bg.preset.silver", hex: "#D7D7D7", swatchRGB: (0.843, 0.843, 0.843)),
        .init(id: "warm", labelKey: "settings.bg.preset.warm", hex: "#F4EFE6", swatchRGB: (0.957, 0.937, 0.902)),
        .init(id: "mist", labelKey: "settings.bg.preset.mist", hex: "#ECF2F8", swatchRGB: (0.925, 0.949, 0.973)),
        .init(id: "sage", labelKey: "settings.bg.preset.sage", hex: "#EDF3EE", swatchRGB: (0.929, 0.953, 0.933)),
        .init(id: "lavender", labelKey: "settings.bg.preset.lavender", hex: "#F2EEF7", swatchRGB: (0.949, 0.933, 0.969)),
    ]
}

@MainActor @Observable
final class WorkspaceThemeStore {
    static let shared = WorkspaceThemeStore()

    private static let defaultsKey = "megent.ui.backgroundColorHex"
    private static let glassKey = "megent.ui.glass"
    private static let glassColorKey = "megent.ui.glassColor"

    /// 玻璃效果：侧栏和主区域是浮在底色上的两块液态玻璃（默认开）
    var glass: Bool {
        didSet { UserDefaults.standard.set(glass, forKey: Self.glassKey) }
    }
    /// 玻璃效果下的彩色底：开 = 柔和彩色渐变；关 = 用"预设"里选的颜色（默认开）
    var glassColor: Bool {
        didSet { UserDefaults.standard.set(glassColor, forKey: Self.glassColorKey) }
    }

    /// Empty string means default adaptive palette; otherwise `#RRGGBB`.
    var customHex: String {
        didSet {
            UserDefaults.standard.set(customHex, forKey: Self.defaultsKey)
        }
    }

    private init() {
        self.customHex = UserDefaults.standard.string(forKey: Self.defaultsKey) ?? ""
        self.glass = UserDefaults.standard.object(forKey: Self.glassKey) as? Bool ?? true
        self.glassColor = UserDefaults.standard.object(forKey: Self.glassColorKey) as? Bool ?? true
    }

    var isDefault: Bool { customHex.isEmpty }

    var activePresetId: String? {
        if customHex.isEmpty { return "default" }
        let normalized = customHex.uppercased()
        return WorkspaceBackgroundPreset.all.first(where: { $0.hex.uppercased() == normalized })?.id
    }

    var pickerColor: Color {
        if let rgb = Self.parseHex(customHex) {
            return Color(.sRGB, red: rgb.0, green: rgb.1, blue: rgb.2, opacity: 1)
        }
        return Color(.sRGB, red: 0.973, green: 0.973, blue: 0.973, opacity: 1)
    }

    func selectPreset(_ preset: WorkspaceBackgroundPreset) {
        customHex = preset.hex
    }

    func setCustomColor(_ color: Color) {
        guard let nsColor = NSColor(color).usingColorSpace(.sRGB) else { return }
        let r = Int(round(max(0, min(1, nsColor.redComponent)) * 255))
        let g = Int(round(max(0, min(1, nsColor.greenComponent)) * 255))
        let b = Int(round(max(0, min(1, nsColor.blueComponent)) * 255))
        customHex = String(format: "#%02X%02X%02X", r, g, b)
    }

    func reset() {
        customHex = ""
    }

    fileprivate var parsedRGB: (CGFloat, CGFloat, CGFloat)? {
        Self.parseHex(customHex)
    }

    private static func parseHex(_ hex: String) -> (CGFloat, CGFloat, CGFloat)? {
        let cleaned = hex.trimmingCharacters(in: .whitespacesAndNewlines).replacingOccurrences(of: "#", with: "")
        guard cleaned.count == 6, let value = UInt32(cleaned, radix: 16) else { return nil }
        let r = CGFloat((value >> 16) & 0xFF) / 255.0
        let g = CGFloat((value >> 8) & 0xFF) / 255.0
        let b = CGFloat(value & 0xFF) / 255.0
        return (r, g, b)
    }
}

@MainActor
enum WorkspaceStyle {
    /// Primary monochrome ink (deep carbon in light mode, crisp porcelain in dark mode).
    static let ink = adaptive(whiteLight: 0.08, whiteDark: 0.96)
    static let onInk = adaptive(whiteLight: 1.00, whiteDark: 0.07)
    static let inkSecondary = adaptive(whiteLight: 0.22, whiteDark: 0.84)

    /// Neutral gray tint for native macOS controls (switches, checkboxes, focus rings)
    /// calibrated so white checkmarks/knobs always maintain strong contrast in both modes.
    static let tint = adaptive(whiteLight: 0.20, whiteDark: 0.44)

    static var primaryGradient: LinearGradient {
        LinearGradient(
            colors: [ink, inkSecondary],
            startPoint: .topLeading,
            endPoint: .bottomTrailing
        )
    }

    static var glass: Bool { WorkspaceThemeStore.shared.glass }

    static var sidebar: Color {
        if glass { return .clear }
        guard let rgb = WorkspaceThemeStore.shared.parsedRGB else {
            return adaptive(whiteLight: 0.945, whiteDark: 0.055)
        }
        let light = blend(rgb, toward: (0, 0, 0), amount: 0.045)
        let dark = blend(rgb, toward: (0, 0, 0), amount: 0.84)
        return adaptive(light: light, dark: dark)
    }

    static var canvas: Color {
        glass ? .clear : solidCanvas
    }

    /// 不管玻璃开没开的底色（玻璃效果关掉彩色底时，窗口最底层用它）
    static var solidCanvas: Color {
        guard let rgb = WorkspaceThemeStore.shared.parsedRGB else {
            return adaptive(whiteLight: 0.973, whiteDark: 0.075)
        }
        let light = NSColor(srgbRed: rgb.0, green: rgb.1, blue: rgb.2, alpha: 1)
        let dark = blend(rgb, toward: (0, 0, 0), amount: 0.78)
        return adaptive(light: light, dark: dark)
    }

    static var surface: Color {
        if glass {
            return adaptive(light: NSColor(white: 1, alpha: 0.55), dark: NSColor(white: 1, alpha: 0.06))
        }
        guard let rgb = WorkspaceThemeStore.shared.parsedRGB else {
            return adaptive(whiteLight: 1.000, whiteDark: 0.110)
        }
        let light = blend(rgb, toward: (1, 1, 1), amount: 0.45)
        let dark = blend(rgb, toward: (0, 0, 0), amount: 0.72)
        return adaptive(light: light, dark: dark)
    }

    static var surfaceElevated: Color {
        if glass {
            return adaptive(light: NSColor(white: 1, alpha: 0.72), dark: NSColor(white: 1, alpha: 0.10))
        }
        guard let rgb = WorkspaceThemeStore.shared.parsedRGB else {
            return adaptive(whiteLight: 1.000, whiteDark: 0.135)
        }
        let light = blend(rgb, toward: (1, 1, 1), amount: 0.60)
        let dark = blend(rgb, toward: (0, 0, 0), amount: 0.66)
        return adaptive(light: light, dark: dark)
    }

    static var surfaceMuted: Color {
        if glass {
            return adaptive(light: NSColor(white: 0, alpha: 0.05), dark: NSColor(white: 1, alpha: 0.08))
        }
        guard let rgb = WorkspaceThemeStore.shared.parsedRGB else {
            return adaptive(whiteLight: 0.935, whiteDark: 0.165)
        }
        let light = blend(rgb, toward: (0, 0, 0), amount: 0.07)
        let dark = blend(rgb, toward: (0, 0, 0), amount: 0.62)
        return adaptive(light: light, dark: dark)
    }

    static let userBubble = adaptive(whiteLight: 0.925, whiteDark: 0.180)
    static let userBubbleLine = adaptive(
        light: NSColor(white: 0.0, alpha: 0.09),
        dark: NSColor(white: 1.0, alpha: 0.12))

    static let line = adaptive(
        light: NSColor(white: 0.0, alpha: 0.08),
        dark: NSColor(white: 1.0, alpha: 0.09))

    static let lineStrong = adaptive(
        light: NSColor(white: 0.0, alpha: 0.16),
        dark: NSColor(white: 1.0, alpha: 0.18))

    static let shadow = adaptive(
        light: NSColor(white: 0.0, alpha: 0.05),
        dark: NSColor(white: 0.0, alpha: 0.36))

    static let statusActive = ink
    static let statusMuted = adaptive(whiteLight: 0.48, whiteDark: 0.58)
    static let statusAlert = ink

    private static func blend(
        _ base: (CGFloat, CGFloat, CGFloat),
        toward target: (CGFloat, CGFloat, CGFloat),
        amount: CGFloat
    ) -> NSColor {
        let t = max(0, min(1, amount))
        return NSColor(
            srgbRed: base.0 + (target.0 - base.0) * t,
            green: base.1 + (target.1 - base.1) * t,
            blue: base.2 + (target.2 - base.2) * t,
            alpha: 1
        )
    }

    private static func adaptive(whiteLight: CGFloat, whiteDark: CGFloat, alpha: CGFloat = 1) -> Color {
        adaptive(
            light: NSColor(white: whiteLight, alpha: alpha),
            dark: NSColor(white: whiteDark, alpha: alpha)
        )
    }

    private static func adaptive(light: NSColor, dark: NSColor) -> Color {
        Color(nsColor: NSColor(name: nil) { appearance in
            appearance.bestMatch(from: [.darkAqua, .aqua]) == .darkAqua ? dark : light
        })
    }
}

/// Makes the unified top bar draggable without interfering with text selection inside the content area.
struct WindowDragArea: NSViewRepresentable {
    func makeNSView(context: Context) -> NSView {
        DraggableNSView()
    }

    func updateNSView(_ nsView: NSView, context: Context) {}

    private final class DraggableNSView: NSView {
        override var mouseDownCanMoveWindow: Bool { true }

        override func mouseUp(with event: NSEvent) {
            super.mouseUp(with: event)
            guard event.clickCount == 2 else { return }
            if UserDefaults.standard.string(forKey: "AppleActionOnDoubleClick") == "Minimize" {
                window?.miniaturize(nil)
            } else {
                window?.performZoom(nil)
            }
        }
    }
}

struct MEgentLogo: View {
    let size: CGFloat
    var cornerRadiusRatio: CGFloat = 0.24
    var state: MEgentMotionState = .idle
    var showTile = true

    static let artwork = Bundle.module.url(forResource: "AppIcon", withExtension: "icns")
        .flatMap { NSImage(contentsOf: $0) }

    @Environment(\.accessibilityReduceMotion) private var reduceMotion

    var body: some View {
        if state.isAnimating && !reduceMotion {
            // The logo animates for as long as a task runs or something waits for the user. Drawn by SwiftUI,
            // each of its frames made the whole window (chat, sidebar…) lay out again, so scrolling stuttered.
            // Drawn into a layer, a frame touches nothing else.
            MotionLayer(size: size, state: state, showTile: showTile, cornerRadiusRatio: cornerRadiusRatio)
                .frame(width: size, height: size)
                .accessibilityHidden(true)
        } else {
            MEgentMotionView(
                size: size,
                state: state,
                showTile: showTile,
                cornerRadiusRatio: cornerRadiusRatio
            )
        }
    }
}

struct WorkspaceIcon: View {
    let symbol: String
    var inverted = false
    var size: CGFloat = 34

    var body: some View {
        Image(systemName: symbol)
            .font(.system(size: size * 0.44, weight: .semibold))
            .foregroundStyle(inverted ? WorkspaceStyle.onInk : Color.primary.opacity(0.85))
            .frame(width: size, height: size)
            .background(
                inverted ? WorkspaceStyle.ink : WorkspaceStyle.surfaceMuted,
                in: RoundedRectangle(cornerRadius: size * 0.28, style: .continuous)
            )
            .overlay {
                RoundedRectangle(cornerRadius: size * 0.28, style: .continuous)
                    .strokeBorder(WorkspaceStyle.line, lineWidth: 0.5)
                    .allowsHitTesting(false)
            }
            .accessibilityHidden(true)
    }
}

struct StatusDot: View {
    var filled = true
    var size: CGFloat = 7
    var halo = false

    var body: some View {
        ZStack {
            if halo {
                Circle()
                    .fill(Color.primary.opacity(0.15))
                    .frame(width: size * 2.1, height: size * 2.1)
            }
            if filled {
                Circle()
                    .fill(WorkspaceStyle.ink)
                    .frame(width: size, height: size)
            } else {
                Circle()
                    .strokeBorder(WorkspaceStyle.statusMuted, lineWidth: 1.5)
                    .frame(width: size, height: size)
            }
        }
        .frame(width: size * 2.1, height: size * 2.1)
        .accessibilityHidden(true)
    }
}

struct StatusPill: View {
    let text: String
    var icon: String? = nil
    var showDot = false
    var dotFilled = true
    var inverted = false
    var muted = false

    var body: some View {
        let fg: Color = inverted ? WorkspaceStyle.onInk : (muted ? .secondary : .primary)
        let bg: Color = inverted ? WorkspaceStyle.ink : WorkspaceStyle.surfaceMuted
        let border: Color = inverted ? .clear : WorkspaceStyle.line

        HStack(spacing: 5) {
            if showDot {
                Circle()
                    .fill(inverted ? WorkspaceStyle.onInk : (dotFilled ? WorkspaceStyle.ink : WorkspaceStyle.statusMuted))
                    .frame(width: 6, height: 6)
            } else if let icon {
                Image(systemName: icon)
                    .font(.system(size: 10.5, weight: .semibold))
            }
            Text(text)
                .font(.system(size: 11.5, weight: .medium))
                .lineLimit(1)
        }
        .foregroundStyle(fg)
        .padding(.horizontal, 9)
        .padding(.vertical, 4)
        .background(bg, in: Capsule())
        .overlay {
            Capsule().strokeBorder(border, lineWidth: 0.5)
                .allowsHitTesting(false)
        }
    }
}

struct WorkspaceNotice: View {
    let text: String
    var icon = "exclamationmark.triangle.fill"

    var body: some View {
        HStack(alignment: .top, spacing: 10) {
            Image(systemName: icon)
                .font(.system(size: 13.5, weight: .semibold))
                .foregroundStyle(.primary)
                .padding(.top, 1)
                .accessibilityHidden(true)
            Text(text)
                .font(.system(size: 12.5))
                .foregroundStyle(.primary)
                .fixedSize(horizontal: false, vertical: true)
                .frame(maxWidth: .infinity, alignment: .leading)
        }
        .padding(.horizontal, 13)
        .padding(.vertical, 10)
        .background(WorkspaceStyle.surfaceMuted, in: RoundedRectangle(cornerRadius: 11, style: .continuous))
        .overlay {
            RoundedRectangle(cornerRadius: 11, style: .continuous)
                .strokeBorder(WorkspaceStyle.lineStrong, lineWidth: 0.75)
                .allowsHitTesting(false)
        }
    }
}

struct WorkspacePanel<Content: View>: View {
    var padding: CGFloat = 16
    var cornerRadius: CGFloat = 14
    var background: Color? = nil
    var borderColor: Color = WorkspaceStyle.line
    var borderWidth: CGFloat = 0.75
    var elevated = true
    @ViewBuilder var content: Content

    var body: some View {
        let resolvedBackground = background ?? WorkspaceStyle.surface
        content
            .padding(padding)
            .frame(maxWidth: .infinity, alignment: .leading)
            .background(resolvedBackground, in: RoundedRectangle(cornerRadius: cornerRadius, style: .continuous))
            .overlay {
                RoundedRectangle(cornerRadius: cornerRadius, style: .continuous)
                    .strokeBorder(borderColor, lineWidth: borderWidth)
                    .allowsHitTesting(false)
            }
            .shadow(color: elevated ? WorkspaceStyle.shadow : .clear, radius: elevated ? 10 : 0, x: 0, y: 2)
    }
}

struct WorkspaceActionStyle: ButtonStyle {
    @Environment(\.isEnabled) private var enabled
    @UIState private var hovered = false

    func makeBody(configuration: Configuration) -> some View {
        configuration.label
            .background(
                configuration.isPressed
                    ? WorkspaceStyle.surfaceMuted
                    : (hovered && enabled ? WorkspaceStyle.surfaceElevated : WorkspaceStyle.surface),
                in: RoundedRectangle(cornerRadius: 13, style: .continuous)
            )
            .overlay {
                RoundedRectangle(cornerRadius: 13, style: .continuous)
                    .strokeBorder(
                        hovered && enabled ? WorkspaceStyle.ink.opacity(0.45) : WorkspaceStyle.line,
                        lineWidth: hovered && enabled ? 1 : 0.75
                    )
                    .allowsHitTesting(false)
            }
            .shadow(color: WorkspaceStyle.shadow, radius: hovered && enabled ? 12 : 6, x: 0, y: 2)
            .scaleEffect(configuration.isPressed ? 0.985 : 1)
            .opacity(enabled ? 1 : 0.50)
            .animation(.easeOut(duration: 0.14), value: hovered)
            .animation(.easeOut(duration: 0.10), value: configuration.isPressed)
            .onHover { hovered = $0 }
    }
}

struct ToolbarPillButtonStyle: ButtonStyle {
    @Environment(\.isEnabled) private var enabled
    var active = false
    @UIState private var hovered = false

    func makeBody(configuration: Configuration) -> some View {
        let fill: Color = {
            if active { return WorkspaceStyle.ink }
            if configuration.isPressed { return WorkspaceStyle.surfaceMuted }
            if hovered && enabled { return WorkspaceStyle.surfaceMuted }
            return WorkspaceStyle.surface
        }()
        let border: Color = {
            if active { return .clear }
            if hovered && enabled { return WorkspaceStyle.lineStrong }
            return WorkspaceStyle.line
        }()
        let foreground: Color = active ? WorkspaceStyle.onInk : .primary

        return configuration.label
            .font(.system(size: 12.5, weight: .medium))
            .foregroundStyle(foreground)
            .padding(.horizontal, 11)
            .padding(.vertical, 6)
            .background(fill, in: Capsule())
            .overlay {
                Capsule().strokeBorder(border, lineWidth: 0.75)
                    .allowsHitTesting(false)
            }
            .scaleEffect(configuration.isPressed ? 0.97 : 1)
            .opacity(enabled ? 1 : 0.42)
            .animation(.easeOut(duration: 0.12), value: hovered)
            .onHover { hovered = $0 }
    }
}

struct PrimaryBrandButtonStyle: ButtonStyle {
    @Environment(\.isEnabled) private var enabled
    var compact = false
    @UIState private var hovered = false

    func makeBody(configuration: Configuration) -> some View {
        configuration.label
            .font(.system(size: compact ? 12.5 : 13, weight: .semibold))
            .foregroundStyle(WorkspaceStyle.onInk)
            .padding(.horizontal, compact ? 13 : 16)
            .padding(.vertical, compact ? 6.5 : 8.5)
            .background(
                WorkspaceStyle.primaryGradient.opacity(configuration.isPressed ? 0.84 : (hovered && enabled ? 0.90 : 1)),
                in: RoundedRectangle(cornerRadius: compact ? 9 : 10, style: .continuous)
            )
            .shadow(color: enabled ? WorkspaceStyle.shadow : .clear, radius: 8, x: 0, y: 3)
            .scaleEffect(configuration.isPressed ? 0.98 : 1)
            .opacity(enabled ? 1 : 0.40)
            .animation(.easeOut(duration: 0.12), value: hovered)
            .onHover { hovered = $0 }
    }
}

/// 玻璃效果下窗口最底层：柔和的彩色渐变（深色模式换成暗、低饱和的版本），或者"预设"里选的纯色。
struct WorkspaceBackdrop: View {
    @Environment(\.colorScheme) private var scheme

    var body: some View {
        if WorkspaceThemeStore.shared.glassColor {
            let dark = scheme == .dark
            ZStack {
                LinearGradient(colors: dark ? [rgb(0x15161A), rgb(0x1B1D24)] : [rgb(0xF6E6DC), rgb(0xE3EAFB)],
                               startPoint: .topLeading, endPoint: .bottomTrailing)
                blob(dark ? rgb(0x5A3330) : rgb(0xFFB8A3), at: UnitPoint(x: 0.12, y: 0.08), radius: 600)
                blob(dark ? rgb(0x263A6A) : rgb(0xA9C2FF), at: UnitPoint(x: 0.92, y: 0.18), radius: 680)
                blob(dark ? rgb(0x214838) : rgb(0xAEE8CC), at: UnitPoint(x: 0.6, y: 0.98), radius: 680)
                blob(dark ? rgb(0x3A2A55) : rgb(0xD5C2FF), at: UnitPoint(x: 0.05, y: 0.95), radius: 480)
            }
        } else {
            WorkspaceStyle.solidCanvas
        }
    }

    private func blob(_ color: Color, at center: UnitPoint, radius: CGFloat) -> some View {
        RadialGradient(colors: [color, color.opacity(0)], center: center, startRadius: 0, endRadius: radius)
    }

    private func rgb(_ hex: UInt32) -> Color {
        Color(.sRGB, red: Double((hex >> 16) & 0xFF) / 255, green: Double((hex >> 8) & 0xFF) / 255,
              blue: Double(hex & 0xFF) / 255, opacity: 1)
    }
}

/// 玻璃效果下把一块区域做成圆角液态玻璃板；`clip` 让里面的顶栏等背景也跟着圆角。
/// 开关切换时只换参数、不换视图结构：不然里面的页面会被当成新页面重建（设置页会跳回第一栏）。
struct GlassPanel: ViewModifier {
    let on: Bool
    var radius: CGFloat = 18
    var clip = true

    func body(content: Content) -> some View {
        let shape = RoundedRectangle(cornerRadius: on ? radius : 0, style: .continuous)
        Group {
            if clip {
                content.clipShape(shape)
            } else {
                content
            }
        }
        .modifier(GlassBackdropEffect(on: on, shape: shape))
        .shadow(color: .black.opacity(on ? 0.06 : 0), radius: 12, y: 4)
    }
}

private struct GlassBackdropEffect: ViewModifier {
    let on: Bool
    let shape: RoundedRectangle

    func body(content: Content) -> some View {
        if #available(macOS 26.0, *) {
            content.glassEffect(on ? .regular : .identity, in: shape)
        } else {
            content.background(on ? AnyShapeStyle(.ultraThinMaterial) : AnyShapeStyle(Color.clear), in: shape)
        }
    }
}

/// 玻璃效果下侧栏是往里缩了一圈的玻璃板：把左上角的红黄绿三个按钮一起挪进板里（相对板的位置和原来相对窗口一样）。
/// 系统改窗口大小、进出全屏时会把它们放回原处，所以在这些时候再挪一次。
struct TrafficLightInset: NSViewRepresentable {
    let inset: CGFloat

    func makeNSView(context: Context) -> Inner { Inner() }

    func updateNSView(_ view: Inner, context: Context) {
        view.inset = inset
    }

    final class Inner: NSView {
        var inset: CGFloat = 0 { didSet { if inset != oldValue { apply() } } }
        private var baseX: [NSWindow.ButtonType: CGFloat] = [:]
        private var baseHeight: CGFloat?
        private var tokens: [NSObjectProtocol] = []

        override func viewDidMoveToWindow() {
            super.viewDidMoveToWindow()
            tokens.forEach(NotificationCenter.default.removeObserver)
            tokens = []
            guard let window else { return }
            let names: [Notification.Name] = [NSWindow.didResizeNotification, NSWindow.didEndLiveResizeNotification,
                                              NSWindow.didExitFullScreenNotification, NSWindow.didBecomeKeyNotification]
            tokens = names.map { name in
                NotificationCenter.default.addObserver(forName: name, object: window, queue: .main) { [weak self] _ in
                    MainActor.assumeIsolated { self?.apply() }
                }
            }
            DispatchQueue.main.async { [weak self] in self?.apply() }
        }

        private static let kinds: [NSWindow.ButtonType] = [.closeButton, .miniaturizeButton, .zoomButton]

        private func apply() {
            guard let window, !window.styleMask.contains(.fullScreen),
                  let close = window.standardWindowButton(.closeButton),
                  let container = close.superview?.superview else { return }
            // 系统重新排过版（或第一次）：记下按钮原来的横坐标和标题栏高度
            if baseHeight == nil || abs(container.frame.height - (baseHeight! + inset)) > 0.5 && abs(container.frame.height - baseHeight!) < 0.5 {
                baseHeight = container.frame.height
                for kind in Self.kinds {
                    if let b = window.standardWindowButton(kind) { baseX[kind] = b.frame.origin.x }
                }
            }
            guard let baseHeight else { return }
            // 标题栏容器往下加高 inset（顶边不动），按钮跟着下移；再各自右移 inset
            var frame = container.frame
            frame.size.height = baseHeight + inset
            frame.origin.y = window.frame.height - frame.size.height
            container.frame = frame
            for kind in Self.kinds {
                guard let b = window.standardWindowButton(kind), let x = baseX[kind] else { continue }
                b.setFrameOrigin(NSPoint(x: x + inset, y: b.frame.origin.y))
            }
        }

    }
}
