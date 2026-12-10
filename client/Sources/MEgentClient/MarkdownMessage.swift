import MEgentCore
import SwiftUI

/// Lays out an agent reply written in markdown: headings, lists, quotes, code, formulas and tables
/// instead of the raw **, ## and - the model typed.
struct MarkdownMessage: View {
    let blocks: [MarkdownBlock]
    var fontSize: CGFloat = 13.5
    /// While a reply is arriving, how far along (0…1) each block's entrance is.
    var reveal: ((Int) -> Double)? = nil

    init(text: String, fontSize: CGFloat = 13.5, reveal: ((Int) -> Double)? = nil) {
        blocks = Self.blocks(for: text)
        self.fontSize = fontSize
        self.reveal = reveal
    }

    /// The chat rebuilds every row whenever it redraws; parse each reply once, not on every redraw.
    static func blocks(for text: String) -> [MarkdownBlock] {
        let key = text as NSString
        if let cached = cache.object(forKey: key) { return cached.blocks }
        let blocks = MarkdownBlocks.parse(text)
        cache.setObject(CachedBlocks(blocks), forKey: key)
        return blocks
    }

    private static let cache: NSCache<NSString, CachedBlocks> = {
        let cache = NSCache<NSString, CachedBlocks>()
        cache.countLimit = 400
        return cache
    }()

    var body: some View {
        VStack(alignment: .leading, spacing: 10) {
            ForEach(Array(blocks.enumerated()), id: \.offset) { index, block in
                let placed = blockView(block)
                    .padding(.top, headingGap(block, index: index))
                    .frame(maxWidth: .infinity, alignment: .leading)
                if let reveal {
                    let progress = min(1, max(0, reveal(index)))
                    placed
                        .opacity(progress)
                        .offset(y: 6 * (1 - progress))
                        .blur(radius: 3 * (1 - progress))
                } else {
                    placed
                }
            }
        }
        .fixedSize(horizontal: false, vertical: true)
        .textSelection(.enabled)
    }

    private func headingGap(_ block: MarkdownBlock, index: Int) -> CGFloat {
        if case .heading = block, index > 0 { return 6 }
        return 0
    }

    @ViewBuilder
    private func blockView(_ block: MarkdownBlock) -> some View {
        switch block {
        case let .heading(level, text):
            Text(Self.inline(text, size: headingSize(level), weight: .semibold))
                .foregroundStyle(.primary)
                .lineSpacing(2)

        case let .paragraph(text):
            Text(Self.inline(text, size: fontSize))
                .lineSpacing(4)

        case let .list(items):
            VStack(alignment: .leading, spacing: 5) {
                ForEach(Array(items.enumerated()), id: \.offset) { _, item in
                    HStack(alignment: .firstTextBaseline, spacing: 7) {
                        Text(item.marker ?? Self.bullet(item.level))
                            .font(.system(size: item.marker == nil ? fontSize - 1 : fontSize).monospacedDigit())
                            .foregroundStyle(.secondary)
                            .frame(minWidth: item.marker == nil ? 10 : 16, alignment: .trailing)
                        Text(Self.inline(item.text, size: fontSize))
                            .lineSpacing(4)
                            .frame(maxWidth: .infinity, alignment: .leading)
                    }
                    .padding(.leading, CGFloat(item.level) * 18)
                }
            }

        case let .quote(text):
            HStack(alignment: .top, spacing: 10) {
                RoundedRectangle(cornerRadius: 1.5, style: .continuous)
                    .fill(WorkspaceStyle.lineStrong)
                    .frame(width: 3)
                Text(Self.inline(text, size: fontSize))
                    .lineSpacing(4)
                    .foregroundStyle(.secondary)
            }
            .fixedSize(horizontal: false, vertical: true)

        case let .code(_, text):
            Text(verbatim: text)
                .font(.system(size: fontSize - 1.5, design: .monospaced))
                .lineSpacing(3)
                .padding(.horizontal, 12)
                .padding(.vertical, 10)
                .frame(maxWidth: .infinity, alignment: .leading)
                .background(WorkspaceStyle.userBubble.opacity(0.6), in: RoundedRectangle(cornerRadius: 8, style: .continuous))
            .overlay {
                RoundedRectangle(cornerRadius: 8, style: .continuous)
                    .strokeBorder(WorkspaceStyle.line, lineWidth: 0.75)
                    .allowsHitTesting(false)
            }

        case let .math(source):
            Text(Self.latex(source, size: fontSize + 2))
                .lineSpacing(6)
                .multilineTextAlignment(.center)
                .padding(.vertical, 6)
                .frame(maxWidth: .infinity, alignment: .center)

        case let .table(header, rows):
            table(header: header, rows: rows)

        case .rule:
            Rectangle()
                .fill(WorkspaceStyle.line)
                .frame(height: 0.75)
                .padding(.vertical, 4)
        }
    }

    private func table(header: [String], rows: [[String]]) -> some View {
        Grid(alignment: .leading, horizontalSpacing: 0, verticalSpacing: 0) {
            GridRow {
                ForEach(Array(header.enumerated()), id: \.offset) { _, cell in
                    tableCell(cell, weight: .semibold)
                }
            }
            .background(WorkspaceStyle.userBubble.opacity(0.6))
            ForEach(Array(rows.enumerated()), id: \.offset) { _, row in
                Rectangle().fill(WorkspaceStyle.line).frame(height: 0.75)
                GridRow {
                    ForEach(Array(row.enumerated()), id: \.offset) { _, cell in
                        tableCell(cell, weight: .regular)
                    }
                }
            }
        }
        .clipShape(RoundedRectangle(cornerRadius: 8, style: .continuous))
        .overlay {
            RoundedRectangle(cornerRadius: 8, style: .continuous)
                .strokeBorder(WorkspaceStyle.line, lineWidth: 0.75)
                .allowsHitTesting(false)
        }
    }

    private func tableCell(_ text: String, weight: Font.Weight) -> some View {
        Text(Self.inline(text, size: fontSize - 0.5, weight: weight))
            .lineSpacing(2)
            .padding(.horizontal, 10)
            .padding(.vertical, 6)
            .frame(maxWidth: .infinity, alignment: .leading)
    }

    private func headingSize(_ level: Int) -> CGFloat {
        switch level {
        case 1: fontSize + 4
        case 2: fontSize + 2.5
        case 3: fontSize + 1
        default: fontSize
        }
    }

    private static func bullet(_ level: Int) -> String {
        ["•", "◦", "▪︎"][level % 3]
    }

    // MARK: - Inline text

    static func inline(_ text: String, size: CGFloat, weight: Font.Weight = .regular) -> AttributedString {
        let key = "\(size)|\(weight)|\(text)" as NSString
        if let cached = inlineCache.object(forKey: key) { return cached.value }
        let value = buildInline(text, size: size, weight: weight)
        inlineCache.setObject(CachedInline(value), forKey: key)
        return value
    }

    private static let inlineCache: NSCache<NSString, CachedInline> = {
        let cache = NSCache<NSString, CachedInline>()
        cache.countLimit = 4000
        return cache
    }()

    private static func buildInline(_ text: String, size: CGFloat, weight: Font.Weight) -> AttributedString {
        var result = AttributedString()
        for run in MarkdownInline.parse(text) {
            if run.style.contains(.math) {
                result += latex(run.text, size: size + 0.5, base: weight)
                continue
            }
            var piece = AttributedString(run.text)
            let bold = run.style.contains(.bold) || weight != .regular
            var font: Font = run.style.contains(.code)
                ? .system(size: size - 1, design: .monospaced)
                : .system(size: size)
            font = font.weight(run.style.contains(.bold) ? .semibold : weight)
            if run.style.contains(.italic) { font = font.italic() }
            piece.font = font
            if run.style.contains(.code) {
                piece.backgroundColor = WorkspaceStyle.userBubble
            }
            if run.style.contains(.strike) {
                piece.strikethroughStyle = .single
                piece.foregroundColor = .secondary
            }
            if let link = run.link, let url = URL(string: link) {
                piece.link = url
                piece.foregroundColor = .accentColor
                piece.underlineStyle = .single
            } else if bold {
                piece.foregroundColor = .primary
            }
            result += piece
        }
        return result
    }

    static func latex(_ source: String, size: CGFloat, base: Font.Weight = .regular) -> AttributedString {
        var result = AttributedString()
        for run in LatexText.parse(source) {
            var piece = AttributedString(run.text)
            switch run.position {
            case .normal:
                piece.font = .system(size: size, design: .serif).weight(base)
            case .sup:
                piece.font = .system(size: size * 0.7, design: .serif).weight(base)
                piece.baselineOffset = size * 0.38
            case .sub:
                piece.font = .system(size: size * 0.7, design: .serif).weight(base)
                piece.baselineOffset = -size * 0.2
            }
            result += piece
        }
        return result
    }
}

private final class CachedBlocks {
    let blocks: [MarkdownBlock]
    init(_ blocks: [MarkdownBlock]) { self.blocks = blocks }
}

private final class CachedInline {
    let value: AttributedString
    init(_ value: AttributedString) { self.value = value }
}
