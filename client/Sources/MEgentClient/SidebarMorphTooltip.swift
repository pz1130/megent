import AppKit
import SwiftUI

enum SidebarTipID: Hashable {
    case destination(WorkspaceDestination)
    case pin
    case conversations
    case stop
    case fast
}

struct SidebarTipLabel: Equatable {
    let title: String
    let shortcut: String?

    var width: CGFloat {
        let font = NSFont.systemFont(ofSize: 13, weight: .medium)
        let titleWidth = (title as NSString).size(withAttributes: [.font: font]).width
        let shortcutWidth = shortcut.map {
            ($0 as NSString).size(withAttributes: [.font: NSFont.systemFont(ofSize: 11, weight: .semibold)]).width + 18
        } ?? 0
        return min(248, max(46, ceil(titleWidth + 22 + shortcutWidth)))
    }
}

struct SidebarTipPreference: PreferenceKey {
    struct Entry {
        let label: SidebarTipLabel
        let bounds: Anchor<CGRect>
    }

    static let defaultValue: [SidebarTipID: Entry] = [:]

    static func reduce(value: inout [SidebarTipID: Entry], nextValue: () -> [SidebarTipID: Entry]) {
        value.merge(nextValue(), uniquingKeysWith: { _, latest in latest })
    }
}

struct SidebarTipAnchor: ViewModifier {
    let id: SidebarTipID
    let label: SidebarTipLabel
    @Binding var hovered: SidebarTipID?

    func body(content: Content) -> some View {
        content
            .anchorPreference(key: SidebarTipPreference.self, value: .bounds) {
                [id: .init(label: label, bounds: $0)]
            }
            .onHover { inside in
                if inside { hovered = id }
                else if hovered == id { hovered = nil }
            }
            .onDisappear {
                if hovered == id { hovered = nil }
            }
    }
}

struct SidebarMorphButtonStyle: ButtonStyle {
    @Environment(\.accessibilityReduceMotion) private var reduceMotion

    func makeBody(configuration: Configuration) -> some View {
        configuration.label
            .scaleEffect(configuration.isPressed && !reduceMotion ? 0.97 : 1)
            .animation(reduceMotion ? nil : .interpolatingSpring(stiffness: 520, damping: 16),
                       value: configuration.isPressed)
    }
}

struct SidebarTipTarget: Equatable {
    let label: SidebarTipLabel
    let row: CGRect
}

struct SidebarMorphTooltip: View {
    @Environment(\.accessibilityReduceMotion) private var reduceMotion
    @UIState private var motion = Motion()

    let target: SidebarTipTarget?
    let viewport: CGSize

    private var visibleTarget: SidebarTipTarget? {
        target.flatMap { $0.row.maxY > 0 && $0.row.minY < viewport.height ? $0 : nil }
    }

    var body: some View {
        let frame = motion
        let visibility = min(1, max(0, frame.opacity.position))
        let scale = 0.72 + 0.28 * min(1.15, max(0, frame.opacity.position))
        let center = min(max(20, (frame.top.position + frame.bottom.position) / 2),
                         max(20, viewport.height - 20))

        ZStack(alignment: .topLeading) {
            if let label = frame.label, visibility > 0.001 {
                RoundedRectangle(cornerRadius: 9)
                    .fill(WorkspaceStyle.ink.opacity(0.09 * visibility))
                    .frame(width: frame.rowWidth, height: max(0, frame.bottom.position - frame.top.position))
                    .offset(x: frame.rowLeft, y: frame.top.position)

                let left = viewport.width + 8 - (1 - scale) * 18
                let tail = min(center + 10, max(center - 10, frame.tail.position))
                RoundedRectangle(cornerRadius: 2)
                    .fill(WorkspaceStyle.ink)
                    .frame(width: 10, height: 10)
                    .rotationEffect(.degrees(45))
                    .scaleEffect(scale)
                    .position(x: left, y: tail)
                    .opacity(visibility)

                let width = max(30, frame.width.position)
                let blend = min(1, max(0, frame.labelBlend.position))
                ZStack {
                    if let old = frame.previousLabel, blend < 1 {
                        labelView(old).opacity(1 - blend)
                            .offset(y: -frame.direction * blend * 14)
                            .blur(radius: blend * 3)
                    }
                    labelView(label).opacity(blend)
                        .offset(y: frame.direction * (1 - blend) * 14)
                        .blur(radius: (1 - blend) * 3)
                }
                .frame(width: width, height: 34)
                .background(WorkspaceStyle.ink, in: RoundedRectangle(cornerRadius: 9))
                .clipShape(RoundedRectangle(cornerRadius: 9))
                .scaleEffect(scale, anchor: .leading)
                .offset(x: left, y: center - 17)
                .opacity(visibility)
            }
        }
        .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .topLeading)
        .task(id: Request(target: visibleTarget, reduced: reduceMotion)) {
            await move(to: visibleTarget)
        }
    }

    private func labelView(_ label: SidebarTipLabel) -> some View {
        HStack(spacing: 7) {
            Text(label.title)
                .font(.system(size: 13, weight: .medium))
                .lineLimit(1)
            if let shortcut = label.shortcut {
                Text(shortcut)
                    .font(.system(size: 11, weight: .semibold))
                    .padding(.horizontal, 5)
                    .padding(.vertical, 3)
                    .background(WorkspaceStyle.onInk.opacity(0.14), in: RoundedRectangle(cornerRadius: 6))
                    .fixedSize()
            }
        }
        .foregroundStyle(WorkspaceStyle.onInk)
        .padding(.horizontal, 9)
    }

    private func move(to target: SidebarTipTarget?) async {
        guard !Task.isCancelled else { return }
        if target == nil && !reduceMotion && motion.opacity.position > 0 {
            do { try await Task.sleep(for: .milliseconds(140)) } catch { return }
        }
        guard !Task.isCancelled else { return }
        var frame = motion
        if let target { frame.retarget(target, snap: reduceMotion || frame.opacity.position < 0.3) }
        if reduceMotion {
            if let target { frame = Motion(); frame.retarget(target, snap: true) }
            frame.opacity = WorkspaceSpring(position: target == nil ? 0 : 1)
            motion = frame
            return
        }
        motion = frame
        var clock = WorkspaceSpring.FrameClock()
        while !frame.isAtRest(visible: target != nil) {
            do { try await Task.sleep(for: .milliseconds(16)) } catch { return }
            guard !Task.isCancelled else { return }
            frame.advance(visible: target != nil, step: clock.nextSubstep())
            motion = frame
        }
    }

    private struct Request: Equatable {
        let target: SidebarTipTarget?
        let reduced: Bool
    }

    private struct Motion {
        // Reference: shared lead/trail and fade tokens; tooltip.js tail and visibility springs.
        private static let lead = WorkspaceSpring.Tuning(stiffness: 620, damping: 36)
        private static let trail = WorkspaceSpring.Tuning(stiffness: 190, damping: 19)
        private static let tailSpring = WorkspaceSpring.Tuning(stiffness: 300, damping: 22)
        private static let visibility = WorkspaceSpring.Tuning(stiffness: 420, damping: 24)
        private static let fade = WorkspaceSpring.Tuning(stiffness: 420, damping: 32)

        var top = WorkspaceSpring()
        var bottom = WorkspaceSpring()
        var tail = WorkspaceSpring()
        var width = WorkspaceSpring()
        var opacity = WorkspaceSpring()
        var labelBlend = WorkspaceSpring(position: 1)
        var label: SidebarTipLabel?
        var previousLabel: SidebarTipLabel?
        var direction: CGFloat = 1
        var rowWidth: CGFloat { row.width }
        var rowLeft: CGFloat { row.minX }
        private var row = CGRect.zero
        private var labelWidth: CGFloat = 0

        mutating func retarget(_ target: SidebarTipTarget, snap: Bool) {
            if target.row.midY != row.midY { direction = target.row.midY > row.midY ? 1 : -1 }
            row = target.row
            if target.label != label { labelWidth = target.label.width }
            if snap {
                top = WorkspaceSpring(position: row.minY)
                bottom = WorkspaceSpring(position: row.maxY)
                tail = WorkspaceSpring(position: row.midY)
                width = WorkspaceSpring(position: labelWidth)
                labelBlend = WorkspaceSpring(position: 1)
                previousLabel = nil
            } else if target.label != label {
                previousLabel = label
                labelBlend = WorkspaceSpring()
            }
            label = target.label
        }

        mutating func advance(visible: Bool, step: CGFloat) {
            for _ in 0..<WorkspaceSpring.FrameClock.substeps {
                top.advance(toward: row.minY, tuning: direction > 0 ? Self.trail : Self.lead, step: step)
                bottom.advance(toward: row.maxY, tuning: direction > 0 ? Self.lead : Self.trail, step: step)
                tail.advance(toward: row.midY, tuning: Self.tailSpring, step: step)
                width.advance(toward: labelWidth, tuning: Self.lead, step: step)
                opacity.advance(toward: visible ? 1 : 0, tuning: Self.visibility, step: step)
                labelBlend.advance(toward: 1, tuning: Self.fade, step: step)
            }
        }

        func isAtRest(visible: Bool) -> Bool {
            opacity.isAtRest(at: visible ? 1 : 0, tolerance: 0.001)
                && top.isAtRest(at: row.minY) && bottom.isAtRest(at: row.maxY)
                && tail.isAtRest(at: row.midY) && width.isAtRest(at: labelWidth)
                && labelBlend.isAtRest(at: 1, tolerance: 0.001)
        }
    }
}
