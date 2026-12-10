import SwiftUI

struct WorkspaceTabPill: View {
    static let rowHeight: CGFloat = 32
    static let rowSpacing: CGFloat = 2
    static let inset: CGFloat = 4
    // DesignBookmark tokens.css: --spring-lead and --spring-trail.
    private static let lead = WorkspaceSpring.Tuning(stiffness: 620, damping: 36)
    private static let trail = WorkspaceSpring.Tuning(stiffness: 190, damping: 19)

    let row: Int
    @Environment(\.accessibilityReduceMotion) private var reduceMotion
    @UIState private var top = WorkspaceSpring()
    @UIState private var bottom = WorkspaceSpring()
    @UIState private var previousRow: Int?

    private var targetTop: CGFloat {
        Self.inset + CGFloat(row) * (Self.rowHeight + Self.rowSpacing)
    }

    var body: some View {
        GeometryReader { geometry in
            let snap = previousRow == nil || reduceMotion
            let start = snap ? targetTop : top.position
            let end = snap ? targetTop + Self.rowHeight : bottom.position

            Capsule()
                .fill(WorkspaceStyle.ink)
                .frame(width: max(0, geometry.size.width - 2 * Self.inset), height: max(0, end - start))
                .offset(x: Self.inset, y: start)
        }
        .allowsHitTesting(false)
        .accessibilityHidden(true)
        .task(id: MotionTarget(row: row, reduceMotion: reduceMotion)) {
            await movePill()
        }
    }

    private func movePill() async {
        guard !Task.isCancelled else { return }
        let end = targetTop + Self.rowHeight
        guard let from = previousRow, !reduceMotion else {
            top = WorkspaceSpring(position: targetTop)
            bottom = WorkspaceSpring(position: end)
            previousRow = row
            return
        }
        previousRow = row

        let topSpring = row < from ? Self.lead : Self.trail
        let bottomSpring = row < from ? Self.trail : Self.lead
        var clock = WorkspaceSpring.FrameClock()

        while !top.isAtRest(at: targetTop) || !bottom.isAtRest(at: end) {
            do { try await Task.sleep(for: .milliseconds(16)) } catch { return }
            guard !Task.isCancelled else { return }
            let step = clock.nextSubstep()

            var nextTop = top
            var nextBottom = bottom
            for _ in 0..<WorkspaceSpring.FrameClock.substeps {
                nextTop.advance(toward: targetTop, tuning: topSpring, step: step)
                nextBottom.advance(toward: end, tuning: bottomSpring, step: step)
            }
            top = nextTop
            bottom = nextBottom
        }

        top = WorkspaceSpring(position: targetTop)
        bottom = WorkspaceSpring(position: end)
    }

    private struct MotionTarget: Equatable {
        let row: Int
        let reduceMotion: Bool
    }
}

struct WorkspaceTabPillButtonStyle: ButtonStyle {
    let highlighted: Bool
    @Environment(\.isEnabled) private var enabled
    @Environment(\.accessibilityReduceMotion) private var reduceMotion
    @UIState private var hovered = false

    func makeBody(configuration: Configuration) -> some View {
        configuration.label
            .font(.system(size: 12.5, weight: .medium))
            .foregroundStyle(highlighted ? WorkspaceStyle.onInk : WorkspaceStyle.inkSecondary)
            .animation(reduceMotion ? nil : .easeInOut(duration: 0.25), value: highlighted)
            .opacity(enabled ? (configuration.isPressed ? 0.75 : 1) : 0.42)
            .padding(.horizontal, 11)
            .frame(maxWidth: .infinity, alignment: .leading)
            .frame(height: WorkspaceTabPill.rowHeight)
            .background(!highlighted && enabled && hovered ? Color.primary.opacity(0.06) : .clear, in: Capsule())
            .contentShape(Rectangle())
            .onHover { hovered = $0 }
    }
}
