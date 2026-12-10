import AppKit
import SwiftUI

struct SettingsCategoryBar: View {
    private typealias Category = SettingsView.Category

    @Binding var selection: SettingsView.Category
    @Environment(AppModel.self) private var model
    @Environment(\.accessibilityReduceMotion) private var reduceMotion

    @UIState private var hovered: Category?
    @UIState private var labelWidths: [Category: CGFloat] = [:]
    @FocusState private var focused: Category?

    private static let categories = Category.allCases
    private static let collapsedSize: CGFloat = 40
    private static let minExpandedWidth: CGFloat = 110
    private static let labelHorizontalPadding: CGFloat = 32
    private static let itemSpacing: CGFloat = 12

    private static let idleShadow = Color(nsColor: NSColor(name: nil) { appearance in
        appearance.bestMatch(from: [.darkAqua, .aqua]) == .darkAqua
            ? NSColor(white: 0.0, alpha: 0.42)
            : NSColor(white: 0.0, alpha: 0.08)
    })

    private static let idleIconColor = Color(nsColor: NSColor(name: nil) { appearance in
        appearance.bestMatch(from: [.darkAqua, .aqua]) == .darkAqua
            ? NSColor(white: 0.80, alpha: 1.0)
            : NSColor(white: 0.333, alpha: 1.0) // #555555
    })

    var body: some View {
        let expandedItems = Set(Self.categories.filter { isExpanded($0) })

        ScrollViewReader { proxy in
            ScrollView(.horizontal, showsIndicators: false) {
                HStack(spacing: Self.itemSpacing) {
                    ForEach(Self.categories, id: \.self) { item in
                        pillButton(for: item)
                            .id(item)
                    }
                }
                .padding(.horizontal, 12)
                .padding(.vertical, 14)
                .animation(layoutAnimation, value: expandedItems)
            }
            .onChange(of: selection) { _, next in
                withAnimation(layoutAnimation) {
                    proxy.scrollTo(next, anchor: .center)
                }
            }
            .onChange(of: focused) { _, next in
                guard let next else { return }
                withAnimation(layoutAnimation) {
                    proxy.scrollTo(next, anchor: .center)
                }
            }
        }
        .accessibilityElement(children: .contain)
        .accessibilityIdentifier("settings.categories")
    }

    private var layoutAnimation: Animation {
        reduceMotion
            ? .easeInOut(duration: 0.15)
            : .interpolatingSpring(stiffness: 400, damping: 30)
    }

    private func isExpanded(_ item: Category) -> Bool {
        selection == item || hovered == item || focused == item
    }

    private func expandedWidth(for item: Category) -> CGFloat {
        let measured = labelWidths[item, default: 0]
        return max(Self.minExpandedWidth, ceil(measured) + Self.labelHorizontalPadding)
    }

    private func pillButton(for item: Category) -> some View {
        let title = model.t(item.key)
        let isSelected = selection == item
        let isFocused = focused == item
        let expanded = isExpanded(item)
        let gradient = Self.gradient(for: item)
        let width = expanded ? expandedWidth(for: item) : Self.collapsedSize

        let gradientAnimation: Animation = reduceMotion
            ? .easeInOut(duration: 0.15)
            : .easeInOut(duration: 0.2)
        let iconAnimation: Animation = reduceMotion
            ? .easeInOut(duration: 0.15)
            : .easeInOut(duration: 0.18)
        let labelAnimation: Animation = reduceMotion
            ? .easeInOut(duration: 0.15)
            : (expanded ? .easeOut(duration: 0.2).delay(0.08) : .easeIn(duration: 0.12))

        return Button {
            selection = item
        } label: {
            Color.clear
                .frame(width: width, height: Self.collapsedSize)
                .background {
                    // Soft colored glow blurred beneath the expanded pill
                    Capsule()
                        .fill(gradient)
                        .blur(radius: 11)
                        .offset(y: 6)
                        .opacity(expanded ? 0.50 : 0.0)
                        .animation(gradientAnimation, value: expanded)
                        .allowsHitTesting(false)
                        .accessibilityHidden(true)
                }
                .background {
                    // Idle white circle base with soft drop shadow
                    Capsule()
                        .fill(WorkspaceStyle.surfaceElevated)
                        .shadow(
                            color: expanded ? .clear : Self.idleShadow,
                            radius: 6,
                            x: 0,
                            y: 4
                        )
                        .overlay {
                            Capsule()
                                .strokeBorder(WorkspaceStyle.line, lineWidth: 0.6)
                                .opacity(expanded ? 0 : 1)
                                .allowsHitTesting(false)
                        }
                        .animation(gradientAnimation, value: expanded)
                }
                .overlay {
                    // Gradient fill layer
                    Capsule()
                        .fill(gradient)
                        .opacity(expanded ? 1 : 0)
                        .animation(gradientAnimation, value: expanded)
                        .allowsHitTesting(false)
                }
                .overlay {
                    // Icon (scales to 0 and fades out when expanded)
                    Image(systemName: item.icon)
                        .font(.system(size: 16, weight: .medium))
                        .foregroundStyle(Self.idleIconColor)
                        .scaleEffect(reduceMotion ? 1 : (expanded ? 0.001 : 1))
                        .opacity(expanded ? 0 : 1)
                        .animation(iconAnimation, value: expanded)
                        .allowsHitTesting(false)
                        .accessibilityHidden(true)
                }
                .overlay {
                    // Uppercase white label (measured without affecting collapsed circle bounds)
                    Text(title)
                        .font(.system(size: 10.5, weight: .semibold))
                        .textCase(.uppercase)
                        .tracking(0.85)
                        .foregroundStyle(Color.white)
                        .lineLimit(1)
                        .fixedSize()
                        .onGeometryChange(for: CGFloat.self, of: { $0.size.width }) { measured in
                            if abs((labelWidths[item] ?? 0) - measured) > 0.5 {
                                labelWidths[item] = measured
                            }
                        }
                        .scaleEffect(reduceMotion ? 1 : (expanded ? 1 : 0.72))
                        .opacity(expanded ? 1 : 0)
                        .animation(labelAnimation, value: expanded)
                        .frame(width: width, height: Self.collapsedSize)
                        .clipShape(Capsule())
                        .allowsHitTesting(false)
                }
                .overlay {
                    Capsule()
                        .strokeBorder(WorkspaceStyle.ink, lineWidth: 2)
                        .padding(-3)
                        .opacity(isFocused ? 1 : 0)
                        .allowsHitTesting(false)
                }
                .contentShape(Capsule())
        }
        .buttonStyle(.plain)
        .focused($focused, equals: item)
        .focusEffectDisabled()
        .onHover { hovering in
            if hovering {
                hovered = item
                if selection != item {
                    selection = item
                }
            } else if hovered == item {
                hovered = nil
            }
        }
        .onKeyPress(.leftArrow) {
            moveFocus(from: item, delta: -1)
            return .handled
        }
        .onKeyPress(.rightArrow) {
            moveFocus(from: item, delta: 1)
            return .handled
        }
        .help(title)
        .accessibilityLabel(title)
        .accessibilityAddTraits(isSelected ? .isSelected : [])
    }

    private func moveFocus(from current: Category, delta: Int) {
        let all = Self.categories
        guard let idx = all.firstIndex(of: current) else { return }
        let nextIdx = (idx + delta + all.count) % all.count
        focused = all[nextIdx]
    }

    private static func gradient(for item: Category) -> LinearGradient {
        let (start, end): (UInt32, UInt32) = switch item {
        case .models:         (0x56CCF2, 0x2F80ED) // Blue
        case .communications: (0xA955FF, 0xFF6A88) // Violet Coral
        case .folders:        (0x2DD4BF, 0x0EA5E9) // Aqua Mint
        case .imports:        (0x22C55E, 0x14B8A6) // Green Teal
        case .computer:       (0x6366F1, 0x3B82F6) // Indigo Blue
        case .connectors:     (0xF857A6, 0xFF5858) // Magenta
        case .letgo:          (0xF59E0B, 0xF97316) // Warm Amber
        case .weekly:         (0x38BDF8, 0x6366F1) // Sky Indigo
        case .automation:     (0xFB7185, 0xE11D48) // Rose
        case .management:     (0x34D399, 0x0EA5E9) // Emerald Teal
        case .prompts:        (0xFF8A65, 0xFF5252) // Sunset Coral
        case .storage:        (0x94A3B8, 0x475569) // Slate
        }
        return LinearGradient(
            colors: [Color(hex: start), Color(hex: end)],
            startPoint: .topLeading,
            endPoint: .bottomTrailing
        )
    }
}

private extension Color {
    init(hex: UInt32) {
        self.init(
            .sRGB,
            red: Double((hex >> 16) & 0xFF) / 255.0,
            green: Double((hex >> 8) & 0xFF) / 255.0,
            blue: Double(hex & 0xFF) / 255.0,
            opacity: 1
        )
    }
}
