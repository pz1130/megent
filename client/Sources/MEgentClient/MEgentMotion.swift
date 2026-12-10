import AppKit
import SwiftUI

/// 折叠丝带 M 标识的动态状态，驱动从静止到思考、工作、完成与注意提醒的连贯动效。
enum MEgentMotionState: Equatable, Sendable {
    case idle
    case newSession
    case thinking
    case working
    case completed(Date)
    case attention

    var isAnimating: Bool {
        self != .idle
    }

    /// Seconds the logo stays exactly still, `elapsed` seconds into this state's animation; nil while it moves.
    /// "Needs you" pulses for 0.86 s of every 2.6 s (see computeFrame) and rests the rest of the time.
    func stillFor(elapsed: TimeInterval) -> TimeInterval? {
        guard case .attention = self else { return nil }
        let c = max(0, elapsed).truncatingRemainder(dividingBy: Self.attentionCycle)
        return c >= Self.attentionPulse ? Self.attentionCycle - c : nil
    }

    static let attentionCycle: TimeInterval = 2.6
    static let attentionPulse: TimeInterval = 0.86
}

/// 5 处共享铰链驱动的参数化折叠丝带几何模型（240×140 逻辑坐标系）。
/// 每次变形都通过同一组铰链偏移量生成四段丝带与连续脊线，保证相邻折角严丝合缝不断裂。
struct MRibbonGeometry: Sendable {
    let seg1: Path
    let seg2: Path
    let seg3: Path
    let seg4: Path
    let unifiedClip: Path
    let spine: Path
    let hinges: [CGPoint]

    static let viewBox = CGSize(width: 240, height: 140)
    static let zeroOffsets = Array(repeating: CGSize.zero, count: 5)
    static let rest = MRibbonGeometry(offsets: zeroOffsets)

    init(offsets d: [CGSize]) {
        let off = d.count == 5 ? d : Self.zeroOffsets

        func pt(_ x: CGFloat, _ y: CGFloat, _ idx: Int) -> CGPoint {
            CGPoint(x: x + off[idx].width, y: y + off[idx].height)
        }

        self.hinges = [
            pt(47.3, 97.6, 0),
            pt(81.1, 40.8, 1),
            pt(120.0, 100.5, 2),
            pt(158.9, 40.8, 3),
            pt(192.7, 97.6, 4),
        ]

        // Seg 1: 左外斜柱（底层）
        var p1 = Path()
        p1.move(to: pt(32.35, 89.51, 0))
        p1.addArc(center: pt(47.3, 97.6, 0), radius: 17, startAngle: .degrees(208.4), endAngle: .degrees(28.4), clockwise: true)
        p1.addLine(to: pt(92.05, 50.49, 1))
        p1.addArc(center: pt(77.1, 42.4, 1), radius: 17, startAngle: .degrees(28.4), endAngle: .degrees(208.4), clockwise: true)
        p1.closeSubpath()
        self.seg1 = p1

        // Seg 4: 右外斜柱（底层）
        var p4 = Path()
        p4.move(to: pt(207.65, 89.51, 4))
        p4.addLine(to: pt(177.85, 34.31, 3))
        p4.addArc(center: pt(162.9, 42.4, 3), radius: 17, startAngle: .degrees(-28.4), endAngle: .degrees(151.6), clockwise: true)
        p4.addLine(to: pt(177.75, 105.69, 4))
        p4.addArc(center: pt(192.7, 97.6, 4), radius: 17, startAngle: .degrees(151.6), endAngle: .degrees(-28.4), clockwise: true)
        p4.closeSubpath()
        self.seg4 = p4

        // Seg 2: 左内斜柱（中层，折前盖过 Seg 1）
        var p2 = Path()
        p2.move(to: pt(77.1, 25.4, 1))
        p2.addLine(to: pt(85.8, 25.4, 1))
        p2.addCurve(to: pt(106.5, 43.2, 1), control1: pt(95.8, 25.4, 1), control2: pt(101.6, 33.4, 1))
        p2.addLine(to: pt(131.5, 94.0, 2))
        p2.addCurve(to: pt(120.0, 114.6, 2), control1: pt(134.8, 102.2, 2), control2: pt(128.4, 114.6, 2))
        p2.addCurve(to: pt(101.1, 97.6, 2), control1: pt(111.8, 114.6, 2), control2: pt(105.4, 107.6, 2))
        p2.addLine(to: pt(78.5, 49.0, 1))
        p2.addCurve(to: pt(67.2, 29.8, 1), control1: pt(73.6, 38.8, 1), control2: pt(68.8, 31.6, 1))
        p2.addCurve(to: pt(77.1, 25.4, 1), control1: pt(70.0, 26.8, 1), control2: pt(73.4, 25.4, 1))
        p2.closeSubpath()
        self.seg2 = p2

        // Seg 3: 右内斜柱（顶层，折前盖过 Seg 2 与 Seg 4）
        var p3 = Path()
        p3.move(to: pt(162.9, 25.4, 3))
        p3.addLine(to: pt(154.2, 25.4, 3))
        p3.addCurve(to: pt(133.5, 43.2, 3), control1: pt(144.2, 25.4, 3), control2: pt(138.4, 33.4, 3))
        p3.addLine(to: pt(108.5, 94.0, 2))
        p3.addCurve(to: pt(120.0, 114.6, 2), control1: pt(105.2, 102.2, 2), control2: pt(111.6, 114.6, 2))
        p3.addCurve(to: pt(138.9, 97.6, 2), control1: pt(128.2, 114.6, 2), control2: pt(134.6, 107.6, 2))
        p3.addLine(to: pt(161.5, 49.0, 3))
        p3.addCurve(to: pt(172.8, 29.8, 3), control1: pt(166.4, 38.8, 3), control2: pt(171.2, 31.6, 3))
        p3.addCurve(to: pt(162.9, 25.4, 3), control1: pt(170.0, 26.8, 3), control2: pt(166.6, 25.4, 3))
        p3.closeSubpath()
        self.seg3 = p3

        var clip = Path()
        clip.addPath(p1)
        clip.addPath(p4)
        clip.addPath(p2)
        clip.addPath(p3)
        self.unifiedClip = clip

        // 单条连续中心脊线（用于无断层流光）
        var sp = Path()
        sp.move(to: pt(47.3, 97.6, 0))
        sp.addLine(to: pt(73.0, 48.0, 1))
        sp.addQuadCurve(to: pt(88.8, 48.0, 1), control: pt(81.1, 33.5, 1))
        sp.addLine(to: pt(112.5, 93.0, 2))
        sp.addQuadCurve(to: pt(127.5, 93.0, 2), control: pt(120.0, 108.0, 2))
        sp.addLine(to: pt(151.2, 48.0, 3))
        sp.addQuadCurve(to: pt(167.0, 48.0, 3), control: pt(158.9, 33.5, 3))
        sp.addLine(to: pt(192.7, 97.6, 4))
        self.spine = sp
    }

    /// 沿 5 铰链线性插值采样脊线位置，供「工作中」行进光点使用。
    func samplePoint(at unitProgress: CGFloat) -> CGPoint {
        let clamped = max(0, min(0.9999, unitProgress)) * 4
        let idx = Int(clamped)
        let frac = clamped - CGFloat(idx)
        let a = hinges[idx]
        let b = hinges[idx + 1]
        return CGPoint(x: a.x + (b.x - a.x) * frac, y: a.y + (b.y - a.y) * frac)
    }

    static func sparkPath(center: CGPoint, radius: CGFloat) -> Path {
        var path = Path()
        let c = radius * 0.14
        path.move(to: CGPoint(x: center.x, y: center.y - radius))
        path.addQuadCurve(to: CGPoint(x: center.x + radius, y: center.y),
                          control: CGPoint(x: center.x + c, y: center.y - c))
        path.addQuadCurve(to: CGPoint(x: center.x, y: center.y + radius),
                          control: CGPoint(x: center.x + c, y: center.y + c))
        path.addQuadCurve(to: CGPoint(x: center.x - radius, y: center.y),
                          control: CGPoint(x: center.x - c, y: center.y + c))
        path.addQuadCurve(to: CGPoint(x: center.x, y: center.y - radius),
                          control: CGPoint(x: center.x - c, y: center.y - c))
        path.closeSubpath()
        return path
    }
}

private struct MRibbonPalette {
    let ribbonTop: Color
    let ribbonBottom: Color
    let creaseShadow: Color
    let flowAura: Color
    let flowCore: Color
    let haloColor: Color
    let sparkColor: Color
    let tileBackground: Color
    let tileBorder: Color
    let ambientFill: Color
    let ambientStroke: Color

    static func current(for scheme: ColorScheme) -> MRibbonPalette {
        let isDark = scheme == .dark
        return MRibbonPalette(
            ribbonTop: isDark
                ? Color(red: 0.16, green: 0.48, blue: 1.00)
                : Color(red: 0.094, green: 0.416, blue: 0.988),
            ribbonBottom: isDark
                ? Color(red: 0.04, green: 0.29, blue: 0.84)
                : Color(red: 0.016, green: 0.243, blue: 0.765),
            creaseShadow: Color(red: 0.0, green: 0.09, blue: 0.34),
            flowAura: Color(red: 0.58, green: 0.79, blue: 1.00),
            flowCore: .white,
            haloColor: Color(red: 0.145, green: 0.482, blue: 1.0),
            sparkColor: Color(red: 0.22, green: 0.74, blue: 0.97),
            tileBackground: isDark ? Color(white: 0.13) : .white,
            tileBorder: isDark ? Color.white.opacity(0.10) : Color.black.opacity(0.08),
            ambientFill: Color(red: 0.06, green: 0.36, blue: 0.91).opacity(isDark ? 0.065 : 0.040),
            ambientStroke: Color(red: 0.16, green: 0.49, blue: 1.0).opacity(isDark ? 0.16 : 0.11)
        )
    }
}

/// 折叠丝带 M 动态标识视图，支持从 18pt 徽标到 136pt 主视觉的全尺寸无极缩放。
struct MEgentMotionView: View {
    let size: CGFloat
    var state: MEgentMotionState = .idle
    var showTile = true
    var cornerRadiusRatio: CGFloat = 0.24

    @Environment(\.colorScheme) private var colorScheme
    @Environment(\.accessibilityReduceMotion) private var reduceMotion
    /// One frame at a fixed time (date, and when the current animation cycle started), for MotionLayer.
    var still: (date: Date, anchor: Date)? = nil
    @UIState private var cycleAnchor = Date()
    @UIState private var completedSettled = false

    var body: some View {
        if let still {
            canvasBody(at: still.date, anchor: still.anchor)
                .frame(width: size, height: size)
                .background { tile }
        } else {
            animatedBody
        }
    }

    @ViewBuilder
    private var tile: some View {
        if showTile {
            let palette = MRibbonPalette.current(for: colorScheme)
            RoundedRectangle(cornerRadius: size * cornerRadiusRatio, style: .continuous)
                .fill(palette.tileBackground)
                .overlay {
                    RoundedRectangle(cornerRadius: size * cornerRadiusRatio, style: .continuous)
                        .strokeBorder(palette.tileBorder, lineWidth: max(0.5, size * 0.015))
                }
        }
    }

    private var animatedBody: some View {
        let shouldPause = !state.isAnimating || reduceMotion || completedSettled
        return TimelineView(.animation(minimumInterval: 1.0 / 60, paused: shouldPause)) { timeline in
            canvasBody(at: timeline.date)
        }
        .frame(width: size, height: size)
        .background { tile }
        .task(id: state) {
            completedSettled = false
            if case let .completed(date) = state {
                cycleAnchor = date
                let remaining = max(0, 1.3 - Date().timeIntervalSince(date))
                if remaining == 0 {
                    completedSettled = true
                    return
                }
                try? await Task.sleep(for: .seconds(remaining))
                if !Task.isCancelled {
                    completedSettled = true
                }
            } else {
                cycleAnchor = Date()
            }
        }
        .accessibilityHidden(true)
    }

    private func canvasBody(at date: Date, anchor: Date? = nil) -> some View {
        let palette = MRibbonPalette.current(for: colorScheme)
        let isSmall = size <= 36
        let effectiveState: MEgentMotionState = reduceMotion ? .idle : state
        let elapsed = max(0, date.timeIntervalSince(anchorDate(for: effectiveState, cycle: anchor)))

        return Canvas { context, canvasSize in
            let scaleFactor = min(canvasSize.width / 240, canvasSize.height / 140) * (showTile ? 0.88 : 0.96)
            let frame = computeFrame(state: effectiveState, elapsed: elapsed, isSmall: isSmall)

            context.translateBy(x: canvasSize.width / 2, y: canvasSize.height / 2 + frame.translateY * scaleFactor)
            context.scaleBy(x: scaleFactor * frame.scale, y: scaleFactor * frame.scale)
            context.translateBy(x: -120, y: -70)

            let geom = MRibbonGeometry(offsets: frame.hingeOffsets)

            // 1. 完成态 / 需确认态的外扩纯外轮廓涟漪（destinationOut 擦除内部重叠边）
            if frame.haloOpacity > 0.005 {
                context.drawLayer { haloCtx in
                    haloCtx.opacity = frame.haloOpacity
                    haloCtx.drawLayer { ringCtx in
                        ringCtx.translateBy(x: 120, y: 70)
                        ringCtx.scaleBy(x: frame.haloScale, y: frame.haloScale)
                        ringCtx.translateBy(x: -120, y: -70)
                        let stroke = StrokeStyle(lineWidth: isSmall ? 7.0 : 5.0, lineCap: .round, lineJoin: .round)
                        for seg in [geom.seg1, geom.seg4, geom.seg2, geom.seg3] {
                            ringCtx.stroke(seg, with: .color(palette.haloColor), style: stroke)
                        }
                        ringCtx.blendMode = .destinationOut
                        for seg in [geom.seg1, geom.seg4, geom.seg2, geom.seg3] {
                            ringCtx.fill(seg, with: .color(.black))
                        }
                    }
                }
            }

            // 2. 统一材质的折叠丝带主体 + 三处真实折痕环境光遮蔽阴影
            let ribbonShading = GraphicsContext.Shading.linearGradient(
                Gradient(colors: [palette.ribbonTop, palette.ribbonBottom]),
                startPoint: CGPoint(x: 120, y: 25),
                endPoint: CGPoint(x: 120, y: 115)
            )
            context.fill(geom.seg1, with: ribbonShading)
            drawCreaseAO(
                in: &context, clip: geom.seg1, shadow: palette.creaseShadow, alpha: 0.50,
                center: CGPoint(x: 78, y: 49 + frame.hingeOffsets[1].height), radius: 22
            )

            context.fill(geom.seg4, with: ribbonShading)
            drawCreaseAO(
                in: &context, clip: geom.seg4, shadow: palette.creaseShadow, alpha: 0.50,
                center: CGPoint(x: 162, y: 49 + frame.hingeOffsets[3].height), radius: 22
            )

            context.fill(geom.seg2, with: ribbonShading)
            drawCreaseAO(
                in: &context, clip: geom.seg2, shadow: palette.creaseShadow, alpha: 0.46,
                center: CGPoint(x: 116, y: 86 + frame.hingeOffsets[2].height * 0.6), radius: 22
            )

            context.fill(geom.seg3, with: ribbonShading)

            // 3. 连续脊线流光（思考中往返光脉 / 工作中单向穿流）
            if !frame.flowSegments.isEmpty {
                context.drawLayer { flowCtx in
                    flowCtx.clip(to: geom.unifiedClip)
                    flowCtx.blendMode = .screen
                    flowCtx.addFilter(.blur(radius: isSmall ? 3.5 : 5.5))
                    for seg in frame.flowSegments {
                        let trimmed = geom.spine.trimmedPath(from: seg.start, to: seg.end)
                        flowCtx.stroke(
                            trimmed,
                            with: .color(palette.flowAura.opacity(isSmall ? 0.60 : 0.48)),
                            style: StrokeStyle(lineWidth: 32, lineCap: .round, lineJoin: .round)
                        )
                        let coreInset = (seg.end - seg.start) * 0.22
                        let coreTrimmed = geom.spine.trimmedPath(from: seg.start + coreInset, to: seg.end - coreInset)
                        flowCtx.stroke(
                            coreTrimmed,
                            with: .color(palette.flowCore.opacity(isSmall ? 0.72 : 0.62)),
                            style: StrokeStyle(lineWidth: 14, lineCap: .round, lineJoin: .round)
                        )
                    }
                }

                // 在流光上方保留轻柔折痕层次，使光线看起来穿行在丝带内部
                drawExposedCreases(in: &context, geom: geom, offsets: frame.hingeOffsets, shadow: palette.creaseShadow, alpha: 0.22)
            }

            // 4. 对角折光扫掠（新会话偶尔微闪 / 任务完成礼赞）
            if frame.sweepOpacity > 0.005 {
                context.drawLayer { sweepCtx in
                    sweepCtx.clip(to: geom.unifiedClip)
                    sweepCtx.opacity = frame.sweepOpacity
                    let x = frame.sweepX
                    let shading = GraphicsContext.Shading.linearGradient(
                        Gradient(stops: [
                            .init(color: .white.opacity(0), location: 0.36),
                            .init(color: .white.opacity(0.75), location: 0.50),
                            .init(color: .white.opacity(0), location: 0.64),
                        ]),
                        startPoint: CGPoint(x: x, y: 150),
                        endPoint: CGPoint(x: x + 105, y: -10)
                    )
                    sweepCtx.fill(Path(CGRect(x: -20, y: -10, width: 280, height: 160)), with: shading)
                }
            }

            // 5. 工作中微光点 & 完成瞬态星芒（仅中等及以上尺寸渲染，避免极小头像噪点）
            if let runnerU = frame.runnerProgress, !isSmall {
                let pt = geom.samplePoint(at: runnerU)
                let fade = sin(max(0, min(1, runnerU)) * .pi)
                let dot = Path(ellipseIn: CGRect(x: pt.x - 3.2, y: pt.y - 3.2, width: 6.4, height: 6.4))
                context.fill(dot, with: .color(.white.opacity(0.9 * fade)))
            }

            if frame.sparkOpacity > 0.005 && !isSmall {
                context.drawLayer { sparkCtx in
                    sparkCtx.opacity = frame.sparkOpacity
                    sparkCtx.translateBy(x: 184, y: 24)
                    sparkCtx.rotate(by: .degrees(frame.sparkRotation))
                    sparkCtx.scaleBy(x: frame.sparkScale, y: frame.sparkScale)
                    sparkCtx.fill(MRibbonGeometry.sparkPath(center: .zero, radius: 9), with: .color(palette.sparkColor))
                }
            }
        }
    }

    private func anchorDate(for state: MEgentMotionState, cycle: Date? = nil) -> Date {
        if case let .completed(date) = state {
            return date
        }
        return cycle ?? cycleAnchor
    }

    private func drawExposedCreases(
        in context: inout GraphicsContext,
        geom: MRibbonGeometry,
        offsets: [CGSize],
        shadow: Color,
        alpha: Double
    ) {
        drawCreaseAO(
            in: &context, clip: geom.seg1, shadow: shadow, alpha: alpha,
            center: CGPoint(x: 78, y: 49 + offsets[1].height), radius: 22
        )
        drawCreaseAO(
            in: &context, clip: geom.seg4, shadow: shadow, alpha: alpha,
            center: CGPoint(x: 162, y: 49 + offsets[3].height), radius: 22
        )
        drawCreaseAO(
            in: &context, clip: geom.seg2, shadow: shadow, alpha: alpha,
            center: CGPoint(x: 116, y: 86 + offsets[2].height * 0.6), radius: 22
        )
    }

    private func drawCreaseAO(
        in context: inout GraphicsContext,
        clip: Path,
        shadow: Color,
        alpha: Double,
        center: CGPoint,
        radius: CGFloat
    ) {
        context.drawLayer { aoCtx in
            aoCtx.clip(to: clip)
            let shading = GraphicsContext.Shading.radialGradient(
                Gradient(colors: [shadow.opacity(alpha), shadow.opacity(0)]),
                center: center,
                startRadius: 1,
                endRadius: radius
            )
            aoCtx.fill(clip, with: shading)
        }
    }

    private struct FrameParameters {
        var hingeOffsets = MRibbonGeometry.zeroOffsets
        var translateY: CGFloat = 0
        var scale: CGFloat = 1
        var flowSegments: [(start: CGFloat, end: CGFloat)] = []
        var sweepX: CGFloat = 0
        var sweepOpacity: Double = 0
        var haloScale: CGFloat = 1
        var haloOpacity: Double = 0
        var sparkScale: CGFloat = 0
        var sparkRotation: Double = 0
        var sparkOpacity: Double = 0
        var runnerProgress: CGFloat? = nil
    }

    private func computeFrame(state: MEgentMotionState, elapsed t: TimeInterval, isSmall: Bool) -> FrameParameters {
        var f = FrameParameters()

        switch state {
        case .idle:
            return f

        case .newSession:
            f.translateY = CGFloat(sin(t * 1.15) * 2.2)
            f.scale = CGFloat(1 + sin(t * 0.9) * 0.018)
            let sweepPhase = t.truncatingRemainder(dividingBy: 6.5) / 6.5
            if sweepPhase < 0.28 {
                let p = sweepPhase / 0.28
                f.sweepX = CGFloat(-80 + p * 360)
                f.sweepOpacity = sin(p * .pi) * 0.45
            }

        case .thinking:
            let breath = sin(t * ((2 * .pi) / 2.2))
            let amp: CGFloat = isSmall ? 0.8 : 1.3
            f.hingeOffsets = [
                CGSize(width: 0, height: CGFloat(breath) * amp * 0.3),
                CGSize(width: 0, height: -CGFloat(breath) * amp),
                CGSize(width: 0, height: CGFloat(breath) * amp * 0.55),
                CGSize(width: 0, height: -CGFloat(breath) * amp),
                CGSize(width: 0, height: CGFloat(breath) * amp * 0.3),
            ]
            let cycle = t.truncatingRemainder(dividingBy: 2.2) / 2.2
            let pingPong = cycle < 0.5 ? cycle * 2 : 2 - cycle * 2
            let smoothU = 0.5 - 0.5 * cos(pingPong * .pi)
            let width: CGFloat = isSmall ? 0.34 : 0.28
            let center: CGFloat = 0.08 + CGFloat(smoothU) * 0.84
            f.flowSegments = [(max(0, center - width / 2), min(1, center + width / 2))]

        case .working:
            let omega = (2 * .pi) / 1.15
            let amp: CGFloat = isSmall ? 1.1 : 2.2
            f.hingeOffsets = (0..<5).map { i in
                CGSize(width: 0, height: CGFloat(sin(t * omega - Double(i) * 1.1)) * amp)
            }
            let p = t.truncatingRemainder(dividingBy: 1.15) / 1.15
            let period = 0.58
            let dashLen = 0.22
            var segs: [(CGFloat, CGFloat)] = []
            // 周期包裹，确保流光首尾连续滑入滑出
            for k in -1...2 {
                let s = p * period + Double(k) * period - period
                let e = s + dashLen
                let cs = max(0, min(1, s))
                let ce = max(0, min(1, e))
                if ce > cs + 0.005 {
                    segs.append((CGFloat(cs), CGFloat(ce)))
                }
            }
            f.flowSegments = segs
            f.runnerProgress = CGFloat(p)

        case .completed:
            if t < 0.18 {
                let p = t / 0.18
                f.scale = CGFloat(1 - 0.07 * p * p)
            } else if t < 0.56 {
                let p = (t - 0.18) / 0.38
                var s = 1 - 0.07 * exp(-8 * p) * cos(p * .pi * 2.1)
                if p < 0.45 {
                    s += 0.055 * sin((p / 0.45) * .pi)
                }
                f.scale = CGFloat(s)
            }

            if t >= 0.18 && t <= 0.78 {
                let p = (t - 0.18) / 0.60
                f.sweepX = CGFloat(-80 + p * 360)
                f.sweepOpacity = sin(p * .pi) * 0.95
            }

            if t >= 0.24 && t <= 0.96 {
                let p = (t - 0.24) / 0.72
                let easeOut = 1 - pow(1 - p, 3)
                f.haloScale = CGFloat(1 + easeOut * 0.36)
                f.haloOpacity = (1 - easeOut) * 0.65
            }

            if t >= 0.34 && t <= 0.98 {
                let p = (t - 0.34) / 0.64
                f.sparkScale = CGFloat(sin(p * .pi) * 1.25)
                f.sparkRotation = p * 45
                f.sparkOpacity = sin(p * .pi)
            }

        case .attention:
            let c = t.truncatingRemainder(dividingBy: MEgentMotionState.attentionCycle)
            var pulseLift = 0.0
            var haloP = -1.0
            var haloAlpha = 0.0

            if c < 0.42 {
                let p = c / 0.42
                pulseLift = sin(p * .pi) * 0.045
                haloP = p
                haloAlpha = (1 - p) * 0.55
            } else if c >= 0.32 && c < MEgentMotionState.attentionPulse {
                let p = (c - 0.32) / 0.54
                pulseLift = sin(p * .pi) * 0.025
                haloP = p
                haloAlpha = (1 - p) * 0.35
            }

            if pulseLift > 0 {
                f.scale = CGFloat(1 + pulseLift)
                let lift = CGFloat(pulseLift)
                f.hingeOffsets = [
                    .zero,
                    CGSize(width: 0, height: -lift * 20),
                    CGSize(width: 0, height: -lift * 36),
                    CGSize(width: 0, height: -lift * 20),
                    .zero,
                ]
            }
            if haloP >= 0 {
                let ease = 1 - pow(1 - haloP, 2)
                f.haloScale = CGFloat(1 + ease * 0.28)
                f.haloOpacity = haloAlpha
            }
        }

        return f
    }
}

/// Plays MEgentMotionView in a layer: a display link renders each frame to an image and sets it as the layer's
/// contents, so the animation never asks the SwiftUI window to lay out or redraw anything else.
struct MotionLayer: NSViewRepresentable {
    let size: CGFloat
    let state: MEgentMotionState
    let showTile: Bool
    let cornerRadiusRatio: CGFloat
    @Environment(\.colorScheme) private var colorScheme

    func makeNSView(context: Context) -> MotionLayerView { MotionLayerView() }

    func updateNSView(_ view: MotionLayerView, context: Context) {
        view.configure(size: size, state: state, showTile: showTile,
                       cornerRadiusRatio: cornerRadiusRatio, colorScheme: colorScheme)
    }
}

/// One frame of the logo for ImageRenderer: the view plus the colour scheme it is drawn in.
struct MotionStill: View {
    let motion: MEgentMotionView
    let colorScheme: ColorScheme

    var body: some View {
        motion.environment(\.colorScheme, colorScheme)
    }
}

final class MotionLayerView: NSView {
    private var size: CGFloat = 0
    private var state: MEgentMotionState = .idle
    private var showTile = true
    private var cornerRadiusRatio: CGFloat = 0.24
    private var colorScheme: ColorScheme = .light
    private var anchor = Date()
    private var link: CADisplayLink?
    /// Starts the link again when a still stretch of the animation (the gap between two "needs you" pulses) ends.
    private var wake: DispatchWorkItem?
    /// Kept between frames: a new renderer builds a whole SwiftUI view graph, a kept one only updates it.
    private var renderer: ImageRenderer<MotionStill>?
    private var occlusionObserver: NSObjectProtocol?

    init() {
        super.init(frame: .zero)
        wantsLayer = true
        layer?.contentsGravity = .resize
    }

    required init?(coder: NSCoder) { fatalError("init(coder:) is not used") }

    override func hitTest(_ point: NSPoint) -> NSView? { nil }

    func configure(size: CGFloat, state: MEgentMotionState, showTile: Bool,
                   cornerRadiusRatio: CGFloat, colorScheme: ColorScheme) {
        let changed = state != self.state || size != self.size || showTile != self.showTile
            || cornerRadiusRatio != self.cornerRadiusRatio || colorScheme != self.colorScheme
        if state != self.state { anchor = Date() }
        self.size = size
        self.state = state
        self.showTile = showTile
        self.cornerRadiusRatio = cornerRadiusRatio
        self.colorScheme = colorScheme
        // SwiftUI calls this on every update of the view around the logo; draw again only when something changed.
        guard changed || layer?.contents == nil else { return }
        renderFrame()
        updateLink()
    }

    override func viewDidMoveToWindow() {
        super.viewDidMoveToWindow()
        if let occlusionObserver {
            NotificationCenter.default.removeObserver(occlusionObserver)
            self.occlusionObserver = nil
        }
        if let window {
            occlusionObserver = NotificationCenter.default.addObserver(
                forName: NSWindow.didChangeOcclusionStateNotification, object: window, queue: .main
            ) { [weak self] _ in
                MainActor.assumeIsolated {
                    self?.renderFrame()
                    self?.updateLink()
                }
            }
        }
        renderFrame()
        updateLink()
    }

    override func viewDidChangeBackingProperties() {
        super.viewDidChangeBackingProperties()
        renderFrame()
    }

    private var finished: Bool {
        if case let .completed(date) = state { return Date().timeIntervalSince(date) > 1.3 }
        return !state.isAnimating
    }

    private var onScreen: Bool {
        guard let window else { return false }
        return window.occlusionState.contains(.visible)
    }

    /// Seconds the logo stays still from now on, or nil while it moves.
    private var stillFor: TimeInterval? {
        state.stillFor(elapsed: Date().timeIntervalSince(anchor))
    }

    private func updateLink() {
        wake?.cancel()
        wake = nil
        let still = stillFor
        let wanted = onScreen && !finished && still == nil
        if wanted, link == nil {
            let link = displayLink(target: self, selector: #selector(tick))
            // A small logo moving a point or two per frame looks the same at 30 frames a second, for half the work;
            // the short completion burst keeps 60.
            let rate: Float = { if case .completed = state { return 60 } else { return 30 } }()
            link.preferredFrameRateRange = CAFrameRateRange(minimum: 24, maximum: rate, preferred: rate)
            link.add(to: .main, forMode: .common)
            self.link = link
        } else if !wanted, let link {
            link.invalidate()
            self.link = nil
        }
        if let still, onScreen, !finished {
            let item = DispatchWorkItem { [weak self] in
                MainActor.assumeIsolated {
                    self?.renderFrame()
                    self?.updateLink()
                }
            }
            wake = item
            DispatchQueue.main.asyncAfter(deadline: .now() + still, execute: item)
        }
    }

    @objc private func tick() {
        renderFrame()
        if finished || stillFor != nil { updateLink() }
    }

    private func renderFrame() {
        guard size > 0, let window, onScreen || layer?.contents == nil else { return }
        let still = MotionStill(
            motion: MEgentMotionView(size: size, state: state, showTile: showTile,
                                     cornerRadiusRatio: cornerRadiusRatio, still: (Date(), anchor)),
            colorScheme: colorScheme
        )
        let renderer: ImageRenderer<MotionStill>
        if let kept = self.renderer {
            kept.content = still
            renderer = kept
        } else {
            renderer = ImageRenderer(content: still)
            self.renderer = renderer
        }
        renderer.scale = window.backingScaleFactor
        layer?.contents = renderer.cgImage
    }

    // No deinit: the link holds this view, so it is invalidated when the view leaves its window
    // (viewDidMoveToWindow with no window: onScreen is false, so updateLink drops the link and the wake-up).
}

/// 新会话欢迎页背后的呼吸丝带场：响应光标微视差，输入聚焦时自动向内收敛退让。
/// Where the mouse is over the welcome page (0…1 each way), written on every mouse move. A plain object, not
/// view state: a move changes nothing SwiftUI watches, so the chat page around it is not redrawn; the background
/// reads it on its next frame and eases toward it.
@MainActor
final class WelcomePointer {
    var target = CGPoint(x: 0.5, y: 0.5)
    private var shown = CGPoint(x: 0.5, y: 0.5)
    private var lastStep: Date?

    /// The point to draw at `date`: follows `target` with a 0.22 s-ish ease-out (0.45 s back to the middle).
    func step(at date: Date) -> CGPoint {
        let dt = lastStep.map { min(0.25, max(0, date.timeIntervalSince($0))) } ?? 0
        lastStep = date
        let centring = target == CGPoint(x: 0.5, y: 0.5)
        let k = 1 - exp(-dt / (centring ? 0.15 : 0.07))
        shown.x += (target.x - shown.x) * k
        shown.y += (target.y - shown.y) * k
        return shown
    }
}

struct MNewSessionBackground: View {
    var focused: Bool
    var pointer: WelcomePointer?

    @Environment(\.colorScheme) private var colorScheme
    @Environment(\.accessibilityReduceMotion) private var reduceMotion
    @UIState private var startDate = Date()

    private struct LayerSpec {
        let scale: CGFloat
        let speedX: Double
        let speedY: Double
        let parallax: CGFloat
        let strokeWidth: CGFloat
        let alpha: Double
    }

    private let layers: [LayerSpec] = [
        LayerSpec(scale: 2.35, speedX: 0.18, speedY: 0.13, parallax: 14, strokeWidth: 36, alpha: 0.85),
        LayerSpec(scale: 1.72, speedX: -0.23, speedY: 0.19, parallax: 9, strokeWidth: 26, alpha: 1.00),
        LayerSpec(scale: 1.24, speedX: 0.14, speedY: -0.21, parallax: 5, strokeWidth: 18, alpha: 0.65),
    ]

    var body: some View {
        let palette = MRibbonPalette.current(for: colorScheme)
        let focusFactor = focused ? 0.38 : 1.0
        let scaleCompress: CGFloat = focused ? 0.90 : 1.0

        // The ribbons drift a few points a second: 30 frames a second look the same as the display's 60/120.
        TimelineView(.animation(minimumInterval: 1.0 / 30, paused: reduceMotion || !AppVisibility.shared.visible)) { timeline in
            let t = reduceMotion ? 0 : timeline.date.timeIntervalSince(startDate)
            let pointer = pointer?.step(at: timeline.date) ?? CGPoint(x: 0.5, y: 0.5)
            Canvas { context, size in
                let cx = size.width / 2
                let cy = size.height * 0.46
                let baseScale = min(size.width, size.height) / 155

                var spinePath = Path()
                spinePath.move(to: CGPoint(x: 47.3, y: 97.6))
                spinePath.addLine(to: CGPoint(x: 80.5, y: 36.5))
                spinePath.addLine(to: CGPoint(x: 120.0, y: 102.0))
                spinePath.addLine(to: CGPoint(x: 159.5, y: 36.5))
                spinePath.addLine(to: CGPoint(x: 192.7, y: 97.6))

                for (idx, layer) in layers.enumerated() {
                    let px = (pointer.x - 0.5) * layer.parallax
                    let py = (pointer.y - 0.5) * layer.parallax
                    let driftX = CGFloat(sin(t * layer.speedX + Double(idx) * 2.1) * 10)
                    let driftY = CGFloat(cos(t * layer.speedY + Double(idx) * 1.4) * 6)
                    let breathe = CGFloat(1 + sin(t * (0.28 + Double(idx) * 0.09)) * 0.03)
                    let s = baseScale * layer.scale * breathe * scaleCompress

                    context.drawLayer { layerCtx in
                        layerCtx.opacity = layer.alpha * focusFactor
                        layerCtx.translateBy(x: cx + px + driftX, y: cy + py + driftY)
                        layerCtx.scaleBy(x: s, y: s)
                        layerCtx.translateBy(x: -120, y: -70)

                        layerCtx.stroke(
                            spinePath,
                            with: .color(palette.ambientFill),
                            style: StrokeStyle(lineWidth: layer.strokeWidth, lineCap: .round, lineJoin: .round)
                        )
                        layerCtx.stroke(
                            spinePath,
                            with: .color(palette.ambientStroke),
                            style: StrokeStyle(lineWidth: 1.4 / max(0.3, s), lineCap: .round, lineJoin: .round)
                        )
                    }
                }
            }
        }
        .animation(.easeInOut(duration: 0.35), value: focused)
        .allowsHitTesting(false)
        .accessibilityHidden(true)
    }
}
