import MEgentCore
import Foundation
import SwiftUI

private enum ReplyMotion {
    // DesignBookmark's spring-settle, spring-soft and spring-pop, with unit mass.
    static let words = WorkspaceSpring.Tuning(stiffness: 280, damping: 22)
    static let bubble = Animation.interpolatingSpring(stiffness: 260, damping: 24)
    static let send = Animation.interpolatingSpring(stiffness: 520, damping: 16)
    static let stagger = 0.045
    static let settleTime = 0.36

    static func wordProgress(at seconds: TimeInterval) -> Double {
        springProgress(at: seconds, tuning: words)
    }

    static func springProgress(at seconds: TimeInterval, tuning: WorkspaceSpring.Tuning) -> Double {
        let decay = Double(tuning.damping) / 2
        let angularFrequency = sqrt(Double(tuning.stiffness) - decay * decay)
        let angle = angularFrequency * seconds
        return 1 - exp(-decay * seconds) * (cos(angle) + decay / angularFrequency * sin(angle))
    }
}

struct ReplyBubbleSurface: ViewModifier {
    var ownMessage = false

    func body(content: Content) -> some View {
        let shape = RoundedRectangle(cornerRadius: 15, style: .continuous)
        // The shadow belongs to the bubble shape only: on the whole bubble it is computed from every glyph
        // of the text, an offscreen pass per message on each scroll frame.
        let bubble = content
            .padding(.horizontal, 14)
            .padding(.vertical, 10)
            .background {
                shape
                    .fill(ownMessage ? WorkspaceStyle.userBubble : WorkspaceStyle.surface)
                    .shadow(color: ownMessage ? .clear : WorkspaceStyle.shadow, radius: 6, x: 0, y: 2)
            }
            .overlay {
                shape
                    .strokeBorder(ownMessage ? WorkspaceStyle.userBubbleLine : WorkspaceStyle.line, lineWidth: 0.75)
                    .allowsHitTesting(false)
            }
        if ownMessage {
            OutgoingBubbleLayout { bubble }
        } else {
            bubble.frame(maxWidth: 600, alignment: .leading)
        }
    }
}

private struct OutgoingBubbleLayout: Layout {
    func sizeThatFits(proposal: ProposedViewSize, subviews: Subviews, cache: inout ()) -> CGSize {
        guard let bubble = subviews.first else { return .zero }
        let limit = min(540, proposal.width ?? 540)
        let width = min(limit, bubble.sizeThatFits(.unspecified).width)
        let size = bubble.sizeThatFits(ProposedViewSize(width: width, height: nil))
        return CGSize(width: width, height: size.height)
    }

    func placeSubviews(in bounds: CGRect, proposal: ProposedViewSize, subviews: Subviews, cache: inout ()) {
        subviews.first?.place(at: bounds.origin, anchor: .topLeading,
                              proposal: ProposedViewSize(width: bounds.width, height: bounds.height))
    }
}

struct ReplyMessageText: View {
    let text: String
    /// Agent replies are markdown; what the user typed is shown exactly as typed.
    var markdown = false

    var body: some View {
        if markdown {
            MarkdownMessage(text: text)
        } else {
            Text(verbatim: text)
                .font(.system(size: 13.5))
                .lineSpacing(4)
                .textSelection(.enabled)
        }
    }
}

struct GooThinkingBubble: View {
    @Environment(\.accessibilityReduceMotion) private var reduceMotion
    @UIState private var startedAt = Date.now
    let label: String

    // Use the reference's shared pop spring for the staggered hops.
    private static let hop = WorkspaceSpring.Tuning(stiffness: 520, damping: 16)

    var body: some View {
        // Blur + threshold every frame: 60 a second is plenty (a 120 Hz display would otherwise draw it twice as often).
        TimelineView(.animation(minimumInterval: 1.0 / 60, paused: reduceMotion || !AppVisibility.shared.visible)) { frame in
            let elapsed = max(0, frame.date.timeIntervalSince(startedAt))
            Canvas { context, size in
                let dots = (0..<3).map { index in
                    let x = size.width / 2 + Double(index - 1) * 13
                    let y = size.height / 2 + (reduceMotion ? 0 : lift(for: index, elapsed: elapsed))
                    return Path(ellipseIn: CGRect(x: x - 4.5, y: y - 4.5, width: 9, height: 9))
                }
                if reduceMotion {
                    for dot in dots { context.fill(dot, with: .color(WorkspaceStyle.inkSecondary)) }
                } else {
                    var merged = context
                    merged.addFilter(.alphaThreshold(min: 0.40, color: WorkspaceStyle.inkSecondary))
                    merged.drawLayer { layer in
                        layer.addFilter(.blur(radius: 3.2))
                        layer.drawLayer { ink in
                            for dot in dots { ink.fill(dot, with: .color(.white)) }
                        }
                    }
                }
            }
        }
        .frame(width: 64, height: 40)
        .background(WorkspaceStyle.surface, in: RoundedRectangle(cornerRadius: 15))
        .overlay {
            RoundedRectangle(cornerRadius: 15)
                .strokeBorder(WorkspaceStyle.line, lineWidth: 0.75)
                .allowsHitTesting(false)
        }
        .accessibilityElement(children: .ignore)
        .accessibilityLabel(Text(verbatim: label))
        .help(label)
    }

    private func lift(for index: Int, elapsed: Double) -> Double {
        let phase = (elapsed + 1.08 - Double(index) * 0.17).truncatingRemainder(dividingBy: 1.08)
        let up = ReplyMotion.springProgress(at: phase, tuning: Self.hop)
        let down = ReplyMotion.springProgress(at: max(0, phase - 0.10), tuning: Self.hop)
        return -5 * (up - down)
    }
}

struct ReplySendEntrance: ViewModifier {
    @Environment(\.accessibilityReduceMotion) private var reduceMotion
    @UIState private var appeared = false
    let arrival: Date?

    func body(content: Content) -> some View {
        let entering = !reduceMotion && !appeared && arrival.map { Date.now.timeIntervalSince($0) < 0.30 } == true
        content
            .opacity(entering ? 0 : 1)
            .offset(y: entering ? 8 : 0)
            .scaleEffect(entering ? 0.96 : 1, anchor: .bottomTrailing)
            .task {
                if entering {
                    await Task.yield()
                    withAnimation(ReplyMotion.send) { appeared = true }
                } else {
                    appeared = true
                }
            }
    }
}

struct StreamingReplyBubble: View {
    @Environment(\.accessibilityReduceMotion) private var reduceMotion
    @UIState private var finished = false
    let text: String
    let arrival: Date

    var body: some View {
        if finished || reduceMotion || Date.now.timeIntervalSince(arrival) >= 2.6 {
            ReplyMessageText(text: text, markdown: true).modifier(ReplyBubbleSurface())
        } else if !Self.isPlain(text) {
            // Formatted replies come in block by block; word by word would show the raw markdown first.
            let count = MarkdownMessage.blocks(for: text).count
            let stagger = min(0.12, 2.0 / Double(max(1, count)))
            TimelineView(.animation) { frame in
                let elapsed = max(0, frame.date.timeIntervalSince(arrival))
                MarkdownMessage(text: text) { index in
                    ReplyMotion.wordProgress(at: max(0, elapsed - Double(index) * stagger))
                }
                .modifier(ReplyBubbleSurface())
            }
            .task {
                let duration = Double(count - 1) * stagger + ReplyMotion.settleTime
                let remaining = duration - Date.now.timeIntervalSince(arrival)
                try? await Task.sleep(for: .seconds(max(0, remaining)))
                if !Task.isCancelled { finished = true }
            }
        } else {
            let reveal = ReplyReveal(text)
            TimelineView(.animation) { frame in
                let elapsed = max(0, frame.date.timeIntervalSince(arrival))
                let count = min(reveal.ends.count, Int(elapsed / ReplyMotion.stagger) + 1)
                animatedText(reveal, count: count, elapsed: elapsed)
                    .font(.system(size: 13.5))
                    .lineSpacing(4)
                    .modifier(ReplyBubbleSurface())
                    .animation(ReplyMotion.bubble, value: count)
                    .accessibilityLabel(Text(verbatim: text))
            }
            .task {
                let duration = Double(reveal.ends.count - 1) * ReplyMotion.stagger + ReplyMotion.settleTime
                let remaining = duration - Date.now.timeIntervalSince(arrival)
                try? await Task.sleep(for: .seconds(max(0, remaining)))
                if !Task.isCancelled { finished = true }
            }
        }
    }

    private static func isPlain(_ text: String) -> Bool {
        let blocks = MarkdownMessage.blocks(for: text)
        guard blocks.count == 1, case let .paragraph(body)? = blocks.first else { return false }
        let runs = MarkdownInline.parse(body)
        return runs.count == 1 && runs[0].style.isEmpty && runs[0].link == nil && runs[0].text == body
    }

    @ViewBuilder
    private func animatedText(_ reveal: ReplyReveal, count: Int, elapsed: Double) -> some View {
        if #available(macOS 15.0, *) {
            let settledCount = min(count, max(0, Int((elapsed - ReplyMotion.settleTime) / ReplyMotion.stagger)))
            let partial = (settledCount..<count).reduce(Text(verbatim: reveal.prefix(settledCount))) { composed, index in
                let word = Text(verbatim: reveal.segment(index))
                    .customAttribute(ReplyWord(start: Double(index) * ReplyMotion.stagger))
                return Text("\(composed)\(word)")
            }
            partial.textRenderer(ReplyWordRenderer(elapsed: elapsed))
        } else {
            Text(verbatim: reveal.prefix(count))
        }
    }
}

private struct ReplyReveal {
    let text: String
    let ends: [String.Index]

    init(_ text: String) {
        self.text = text
        var starts: [String.Index] = []
        text.enumerateSubstrings(in: text.startIndex..<text.endIndex, options: [.byWords, .substringNotRequired]) {
            _, range, _, _ in starts.append(range.lowerBound)
        }
        let boundaries = Array(starts.dropFirst()) + [text.endIndex]
        // Group long replies so documents and progress reports take at most about 2.5 seconds.
        let groupSize = (boundaries.count + 49) / 50
        ends = stride(from: groupSize - 1, to: boundaries.count - 1, by: groupSize)
            .map { boundaries[$0] } + [text.endIndex]
    }

    func prefix(_ count: Int) -> String {
        guard count > 0 else { return "" }
        return String(text[..<ends[count - 1]])
    }

    func segment(_ index: Int) -> String {
        let start = index == 0 ? text.startIndex : ends[index - 1]
        return String(text[start..<ends[index]])
    }
}

@available(macOS 15.0, *)
private struct ReplyWord: TextAttribute {
    let start: Double
}

@available(macOS 15.0, *)
private struct ReplyWordRenderer: TextRenderer {
    let elapsed: Double

    func draw(layout: Text.Layout, in context: inout GraphicsContext) {
        for line in layout {
            for run in line {
                guard let word = run[ReplyWord.self] else {
                    context.draw(run)
                    continue
                }
                let progress = ReplyMotion.wordProgress(at: max(0, elapsed - word.start))
                var wordContext = context
                wordContext.opacity *= min(1, max(0, progress))
                wordContext.translateBy(x: 0, y: 6 * (1 - progress))
                wordContext.addFilter(.blur(radius: 4 * max(0, 1 - progress)))
                wordContext.draw(run)
            }
        }
    }
}
