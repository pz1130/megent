// From Uiverse.io by FColombati - https://uiverse.io/FColombati/odd-ladybug-31
// MIT License, Copyright (c) FColombati (Francesco Colombati)

import SwiftUI

/// Animatable conic metallic-glass rim matching `.button::after` in FColombati's odd-ladybug-31.
/// Animates both the conic rotation angle (`--angle-1`) and specular dark-band contrast smoothly.
private struct AnimatableConicGlassBorder: View, Animatable {
    var angleDegrees: Double
    var darkOpacity: Double
    var whiteOpacity: Double
    var borderWidth: CGFloat

    nonisolated var animatableData: AnimatablePair<Double, AnimatablePair<Double, Double>> {
        get { AnimatablePair(angleDegrees, AnimatablePair(darkOpacity, whiteOpacity)) }
        set {
            angleDegrees = newValue.first
            darkOpacity = newValue.second.first
            whiteOpacity = newValue.second.second
        }
    }

    var body: some View {
        ZStack {
            // Base bright white specular rim
            Capsule()
                .strokeBorder(
                    Color.white.opacity(whiteOpacity),
                    lineWidth: borderWidth
                )

            // Rotating conic specular dark/clear bands (`conic-gradient(from var(--angle-1) ...)`)
            Capsule()
                .strokeBorder(
                    AngularGradient(
                        gradient: Gradient(stops: [
                            .init(color: Color.black.opacity(darkOpacity), location: 0.00),
                            .init(color: Color.clear, location: 0.09),
                            .init(color: Color.clear, location: 0.37),
                            .init(color: Color.black.opacity(darkOpacity), location: 0.50),
                            .init(color: Color.clear, location: 0.59),
                            .init(color: Color.clear, location: 0.91),
                            .init(color: Color.black.opacity(darkOpacity), location: 1.00),
                        ]),
                        center: .center,
                        angle: .degrees(angleDegrees)
                    ),
                    lineWidth: borderWidth
                )

            // Fine inner hairline highlight
            Capsule()
                .inset(by: borderWidth * 0.55)
                .strokeBorder(
                    Color.white.opacity(whiteOpacity * 0.78),
                    lineWidth: max(0.5, borderWidth * 0.38)
                )
        }
        .allowsHitTesting(false)
    }
}

/// Animatable diagonal sweeping glint matching `.button .span::after` (`--angle-2` + `background-position`).
private struct AnimatableGlassGlint: View, Animatable {
    var angleDegrees: Double
    var positionFraction: CGFloat
    var opacity: Double

    nonisolated var animatableData: AnimatablePair<Double, CGFloat> {
        get { AnimatablePair(angleDegrees, positionFraction) }
        set {
            angleDegrees = newValue.first
            positionFraction = newValue.second
        }
    }

    var body: some View {
        GeometryReader { geo in
            let w = geo.size.width
            let h = geo.size.height
            let diag = max(w, h) * 2.2

            LinearGradient(
                stops: [
                    .init(color: Color.white.opacity(0.0), location: 0.00),
                    .init(color: Color.white.opacity(opacity), location: 0.42),
                    .init(color: Color.white.opacity(opacity), location: 0.50),
                    .init(color: Color.white.opacity(0.0), location: 0.56),
                ],
                startPoint: .leading,
                endPoint: .trailing
            )
            .frame(width: diag, height: diag)
            .rotationEffect(.degrees(angleDegrees))
            .offset(
                x: (w - diag) * 0.5 + (positionFraction - 0.25) * w * 0.9,
                y: (h - diag) * 0.5 + (positionFraction - 0.25) * h * 0.35
            )
            .blendMode(.screen)
        }
        .clipShape(Capsule())
        .allowsHitTesting(false)
    }
}

private struct LiquidGlassMetrics {
    let em: CGFloat
    let isDark: Bool
    let activeHover: Bool
    let activePress: Bool
    let isSelected: Bool
    let borderWidth: CGFloat

    var engaged: Bool { activePress || isSelected }

    var borderAngle: Double {
        engaged ? -45 : (activeHover ? -62 : -18)
    }

    var conicDarkOpacity: Double {
        if isDark {
            return engaged ? 0.56 : (activeHover ? 0.34 : 0.16)
        }
        return engaged ? 0.52 : (activeHover ? 0.30 : 0.13)
    }

    var borderWhiteOpacity: Double {
        if isDark {
            return engaged ? 0.52 : (activeHover ? 0.56 : 0.44)
        }
        return engaged ? 0.88 : (activeHover ? 0.94 : 0.96)
    }

    // Hollow floating shadow: clearly visible when raised, completely vanishes when pressed/selected into the surface
    var shadowBlur: CGFloat {
        activeHover ? Self.clamp(em * 0.08, min: 1.2, max: 5.0) : Self.clamp(em * 0.14, min: 2.0, max: 9.0)
    }

    var shadowOffsetY: CGFloat {
        activeHover ? max(1.2, em * 0.10) : max(2.2, em * 0.18)
    }

    var shadowOpacity: Double {
        engaged ? 0.0 : 0.95
    }

    var glintAngle: Double {
        engaged ? -15 : -45
    }

    var glintPos: CGFloat {
        engaged ? 0.52 : (activeHover ? 0.28 : 0.0)
    }

    var glintOpacity: Double {
        if isDark { return engaged ? 0.14 : 0.24 }
        return engaged ? 0.32 : 0.58
    }

    var textColor: Color {
        if isDark {
            return engaged ? Color.white : Color(white: 0.92)
        }
        return engaged
            ? Color(red: 28.0 / 255.0, green: 28.0 / 255.0, blue: 32.0 / 255.0)
            : Color(red: 52.0 / 255.0, green: 52.0 / 255.0, blue: 56.0 / 255.0)
    }

    // Floating ghost shadow when raised; crisp tight shadow when pressed/selected
    var textShadowY: CGFloat { (engaged || activeHover) ? 0.5 : max(2.0, em * 0.18) }
    var textShadowRadius: CGFloat { (engaged || activeHover) ? 0.3 : max(0.5, em * 0.035) }
    var textShadowOpacity: Double {
        if isDark { return (engaged || activeHover) ? 0.28 : 0.34 }
        return (engaged || activeHover) ? 0.08 : 0.12
    }

    // Outer contact shadow: lifted when idle, flat/gone when pressed-in
    var outerShadowOpacity: Double {
        if engaged { return 0.0 }
        if isDark { return activeHover ? 0.36 : 0.42 }
        return activeHover ? 0.15 : 0.14
    }

    var outerShadowRadius: CGFloat {
        activeHover ? max(1.6, em * 0.12) : max(2.8, em * 0.20)
    }

    var outerShadowY: CGFloat {
        activeHover ? max(1.4, em * 0.11) : max(2.4, em * 0.18)
    }

    static func clamp(_ value: CGFloat, min minVal: CGFloat, max maxVal: CGFloat) -> CGFloat {
        Swift.min(Swift.max(value, minVal), maxVal)
    }
}

/// Pure SwiftUI Liquid Glass pill surface faithful to FColombati's Uiverse.io odd-ladybug-31.
/// Keeps text 100% pixel-sharp (no 3D perspective blur on small desktop text) while delivering
/// clear raised-vs-recessed depth on both pure white (`#FFFFFF`) cards and dark mode.
private struct LiquidGlassSurface<Label: View>: View {
    @Environment(\.colorScheme) private var colorScheme
    @Environment(\.accessibilityReduceMotion) private var reduceMotion

    let isHovered: Bool
    let isPressed: Bool
    let isSelected: Bool
    let isEnabled: Bool
    let fontSize: CGFloat
    let horizontalPadding: CGFloat
    let verticalPadding: CGFloat
    @ViewBuilder let label: () -> Label

    var body: some View {
        let em = fontSize
        let isDark = colorScheme == .dark
        let activeHover = isHovered && isEnabled
        let activePress = isPressed && isEnabled
        let activeSelected = isSelected && isEnabled
        let borderWidth = LiquidGlassMetrics.clamp(em * 0.095, min: 1.25, max: 3.5)

        let m = LiquidGlassMetrics(
            em: em,
            isDark: isDark,
            activeHover: activeHover,
            activePress: activePress,
            isSelected: activeSelected,
            borderWidth: borderWidth
        )

        let pressAnim: Animation? = reduceMotion ? nil : .timingCurve(0.25, 1.0, 0.5, 1.0, duration: 0.26)
        let hoverAnim: Animation? = reduceMotion ? nil : .timingCurve(0.25, 1.0, 0.5, 1.0, duration: 0.36)
        let conicAnim: Animation? = reduceMotion ? nil : .easeInOut(duration: 0.42)

        glassPill(m)
            .background {
                hollowRingShadow(m)
            }
            // Crisp integer-friendly press-in shift without 3D rasterization blur
            .offset(y: reduceMotion ? 0 : (activePress ? 1.5 : (activeSelected ? 1.0 : 0)))
            .opacity(isEnabled ? 1.0 : 0.42)
            .animation(hoverAnim, value: isHovered)
            .animation(pressAnim, value: activePress)
            .animation(pressAnim, value: activeSelected)
            .animation(conicAnim, value: m.borderAngle)
    }

    private func hollowRingShadow(_ m: LiquidGlassMetrics) -> some View {
        Capsule()
            .stroke(
                LinearGradient(
                    colors: [
                        Color.black.opacity(m.isDark ? 0.42 : 0.16),
                        Color.black.opacity(m.isDark ? 0.20 : 0.06),
                    ],
                    startPoint: .top,
                    endPoint: .bottom
                ),
                lineWidth: max(1.0, m.em * 0.10)
            )
            .padding(max(0.8, m.em * 0.04))
            .blur(radius: m.shadowBlur)
            .offset(y: m.shadowOffsetY)
            .opacity(m.shadowOpacity)
            .allowsHitTesting(false)
    }

    private func glassPill(_ m: LiquidGlassMetrics) -> some View {
        label()
            .font(.system(size: m.em, weight: m.isSelected ? .semibold : .medium))
            .tracking(-0.03 * m.em)
            .lineLimit(1)
            .foregroundStyle(m.textColor)
            .shadow(
                color: Color.black.opacity(m.textShadowOpacity),
                radius: m.textShadowRadius,
                x: 0,
                y: m.textShadowY
            )
            .padding(.horizontal, horizontalPadding)
            .padding(.vertical, verticalPadding)
            .background { glassBodyBackground(m) }
            .overlay {
                AnimatableConicGlassBorder(
                    angleDegrees: m.borderAngle,
                    darkOpacity: m.conicDarkOpacity,
                    whiteOpacity: m.borderWhiteOpacity,
                    borderWidth: m.borderWidth
                )
            }
            // Raised floating shadow (disappears cleanly when pressed/selected)
            .shadow(
                color: Color.black.opacity(m.outerShadowOpacity),
                radius: m.outerShadowRadius,
                x: 0,
                y: m.outerShadowY
            )
            // Crisp bottom rim highlight catch when recessed into the surface
            .shadow(
                color: m.engaged ? Color.white.opacity(m.isDark ? 0.18 : 0.95) : .clear,
                radius: 0.5,
                x: 0,
                y: m.engaged ? 1.0 : 0
            )
    }

    private func glassBodyBackground(_ m: LiquidGlassMetrics) -> some View {
        // Keep pressed/selected glass clean and luminous (no muddy dark fill),
        // relying on vanished outer shadow + delicate top inner lip for recessed depth.
        let glassBaseTint: Color = {
            if m.isDark {
                return m.engaged ? Color.black.opacity(0.18) : Color.white.opacity(0.08)
            }
            return m.engaged
                ? Color(white: 0.91, opacity: 0.28)
                : Color(white: 0.94, opacity: 0.34)
        }()

        let sheenColors: [Color] = {
            if m.isDark {
                return m.engaged
                    ? [Color.white.opacity(0.03), Color.white.opacity(0.08), Color.white.opacity(0.06)]
                    : [Color.white.opacity(0.05), Color.white.opacity(0.16), Color.white.opacity(0.05)]
            }
            return m.engaged
                ? [Color.white.opacity(0.15), Color.white.opacity(0.50), Color.white.opacity(0.32)]
                : [Color.white.opacity(0.22), Color.white.opacity(0.72), Color.white.opacity(0.22)]
        }()

        let frostOpacity: Double = m.isDark
            ? (m.engaged ? 0.10 : (m.activeHover ? 0.22 : 0.14))
            : (m.engaged ? 0.38 : (m.activeHover ? 0.76 : 0.64))

        return ZStack {
            glassBaseTint

            // Gentle vertical depth gradient: bright when raised, delicate top recess when pressed/selected
            LinearGradient(
                colors: m.engaged
                    ? [
                        Color.black.opacity(m.isDark ? 0.16 : 0.045),
                        Color.clear,
                        Color.white.opacity(m.isDark ? 0.08 : 0.42),
                    ]
                    : [
                        Color.white.opacity(m.isDark ? 0.10 : 0.42),
                        Color.clear,
                        Color.black.opacity(m.isDark ? 0.12 : 0.03),
                    ],
                startPoint: .top,
                endPoint: .bottom
            )

            LinearGradient(
                colors: sheenColors,
                startPoint: UnitPoint(x: 0.1, y: 0.9),
                endPoint: UnitPoint(x: 0.9, y: 0.1)
            )

            // Soft inner white bevel
            Capsule()
                .stroke(Color.white.opacity(frostOpacity), lineWidth: max(1.1, m.em * 0.16))
                .blur(radius: max(0.8, m.em * 0.08))

            // Primary top inner recessed shadow (clean, light indentation without darkening the fill)
            Capsule()
                .stroke(
                    Color.black.opacity(
                        m.isDark
                            ? (m.engaged ? 0.42 : 0.12)
                            : (m.engaged ? 0.16 : 0.035)
                    ),
                    lineWidth: m.engaged ? max(1.8, m.em * 0.15) : max(0.8, m.em * 0.08)
                )
                .blur(radius: m.engaged ? max(1.6, m.em * 0.13) : max(0.8, m.em * 0.07))
                .offset(y: m.engaged ? max(1.5, m.em * 0.12) : max(0.5, m.em * 0.05))

            // Subtle upper-lip contact groove when pressed/selected
            if m.engaged {
                Capsule()
                    .stroke(
                        Color.black.opacity(m.isDark ? 0.30 : 0.10),
                        lineWidth: max(0.9, m.em * 0.075)
                    )
                    .blur(radius: 0.6)
                    .offset(y: 0.7)
            }

            // Bottom inner white light bounce
            Capsule()
                .stroke(
                    Color.white.opacity(m.isDark ? (m.engaged ? 0.22 : 0.30) : (m.engaged ? 0.92 : 0.86)),
                    lineWidth: max(1.0, m.em * 0.12)
                )
                .blur(radius: max(0.8, m.em * 0.08))
                .offset(y: -max(0.7, m.em * 0.08))

            AnimatableGlassGlint(
                angleDegrees: m.glintAngle,
                positionFraction: m.glintPos,
                opacity: m.glintOpacity
            )
            .padding(m.borderWidth * 0.5)
        }
        .clipShape(Capsule())
    }
}

/// SwiftUI ButtonStyle adaptation of FColombati's Liquid Glass button (`odd-ladybug-31`).
struct LiquidGlassButtonStyle: ButtonStyle {
    @Environment(\.isEnabled) private var enabled

    var fontSize: CGFloat = 13
    var horizontalPadding: CGFloat = 19
    var verticalPadding: CGFloat = 10

    @UIState private var isHovered = false

    func makeBody(configuration: Configuration) -> some View {
        LiquidGlassSurface(
            isHovered: isHovered,
            isPressed: configuration.isPressed,
            isSelected: false,
            isEnabled: enabled,
            fontSize: fontSize,
            horizontalPadding: horizontalPadding,
            verticalPadding: verticalPadding
        ) {
            configuration.label
        }
        .contentShape(Capsule())
        .onHover { isHovered = $0 }
    }
}

/// Internal button style for segmented items so live mouse-down press feedback works smoothly.
private struct LiquidGlassSegmentButtonStyle: ButtonStyle {
    @Environment(\.isEnabled) private var enabled

    let isSelected: Bool
    let fontSize: CGFloat
    let horizontalPadding: CGFloat
    let verticalPadding: CGFloat

    @UIState private var isHovered = false

    func makeBody(configuration: Configuration) -> some View {
        LiquidGlassSurface(
            isHovered: isHovered,
            isPressed: configuration.isPressed,
            isSelected: isSelected,
            isEnabled: enabled,
            fontSize: fontSize,
            horizontalPadding: horizontalPadding,
            verticalPadding: verticalPadding
        ) {
            configuration.label
        }
        .contentShape(Capsule())
        .onHover { isHovered = $0 }
    }
}

/// Segmented option switcher built directly with Liquid Glass pills (no gray tray backdrop).
/// Unselected pills float cleanly above the card; the selected pill recesses crisply into the surface.
struct LiquidGlassSegmentedControl<Value: Hashable>: View {
    @Binding var selection: Value
    let options: [(id: Value, title: String)]
    var fontSize: CGFloat = 13.5
    var horizontalPadding: CGFloat = 19
    var verticalPadding: CGFloat = 10

    var body: some View {
        HStack(spacing: 12) {
            ForEach(options, id: \.id) { option in
                let isSelected = selection == option.id
                Button {
                    guard selection != option.id else { return }
                    selection = option.id
                } label: {
                    Text(option.title)
                }
                .buttonStyle(
                    LiquidGlassSegmentButtonStyle(
                        isSelected: isSelected,
                        fontSize: fontSize,
                        horizontalPadding: horizontalPadding,
                        verticalPadding: verticalPadding
                    )
                )
                .accessibilityAddTraits(isSelected ? .isSelected : [])
            }
        }
    }
}
