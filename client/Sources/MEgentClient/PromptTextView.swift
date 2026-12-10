import AppKit
import SwiftUI

/// The prompt editor. Prompts are markdown sent to the model as written, so the text stays raw,
/// but headings, list items, bold and $placeholders are styled so a long prompt reads like a page.
/// It grows with its text instead of scrolling inside a small box.
struct PromptTextView: NSViewRepresentable {
    @Binding var text: String
    var editable = true
    var fontSize: CGFloat = 13

    private static let inset = NSSize(width: 2, height: 4)

    func makeCoordinator() -> Coordinator { Coordinator(self) }

    func makeNSView(context: Context) -> NSTextView {
        let view = NSTextView(usingTextLayoutManager: false)
        view.delegate = context.coordinator
        view.drawsBackground = false
        view.isRichText = false
        view.importsGraphics = false
        view.allowsUndo = true
        view.isAutomaticQuoteSubstitutionEnabled = false
        view.isAutomaticDashSubstitutionEnabled = false
        view.isAutomaticTextReplacementEnabled = false
        view.isAutomaticSpellingCorrectionEnabled = false
        view.smartInsertDeleteEnabled = false
        view.textContainerInset = Self.inset
        view.textContainer?.lineFragmentPadding = 0
        view.textContainer?.widthTracksTextView = true
        view.textContainer?.heightTracksTextView = false
        view.textContainer?.containerSize = NSSize(width: 0, height: CGFloat.greatestFiniteMagnitude)
        view.isVerticallyResizable = false
        view.isHorizontallyResizable = false
        view.isEditable = editable
        view.isSelectable = true
        view.string = text
        PromptStyler.style(view, fontSize: fontSize)
        return view
    }

    func updateNSView(_ view: NSTextView, context: Context) {
        context.coordinator.parent = self
        view.isEditable = editable
        if view.string != text {
            let selection = view.selectedRanges
            view.string = text
            PromptStyler.style(view, fontSize: fontSize)
            let length = (text as NSString).length
            view.selectedRanges = selection.map {
                let range = $0.rangeValue
                return NSValue(range: NSRange(location: min(range.location, length), length: 0))
            }
        }
    }

    func sizeThatFits(_ proposal: ProposedViewSize, nsView view: NSTextView, context: Context) -> CGSize? {
        guard let width = proposal.width, width.isFinite, width > 0 else { return nil }
        // Measure on a copy. Resizing the live view's container here left it wrapping at whatever
        // width SwiftUI probed last, so the text spilled past the box it was given.
        let storage = NSTextStorage(attributedString: view.attributedString())
        let container = NSTextContainer(size: NSSize(width: max(1, width - Self.inset.width * 2),
                                                     height: .greatestFiniteMagnitude))
        container.lineFragmentPadding = 0
        let layout = NSLayoutManager()
        layout.addTextContainer(container)
        storage.addLayoutManager(layout)
        layout.ensureLayout(for: container)
        let used = layout.usedRect(for: container)
        let bottom = max(used.maxY, layout.extraLineFragmentRect.maxY,
                         layout.defaultLineHeight(for: .systemFont(ofSize: fontSize)))
        return CGSize(width: width, height: ceil(bottom) + Self.inset.height * 2)
    }

    final class Coordinator: NSObject, NSTextViewDelegate {
        var parent: PromptTextView

        init(_ parent: PromptTextView) { self.parent = parent }

        func textDidChange(_ notification: Notification) {
            guard let view = notification.object as? NSTextView else { return }
            if !view.hasMarkedText() { PromptStyler.style(view, fontSize: parent.fontSize) }
            parent.text = view.string
        }
    }
}

enum PromptStyler {
    private static let heading = try! NSRegularExpression(pattern: "^(#{1,6})[ \\t]+.*$", options: .anchorsMatchLines)
    private static let listItem = try! NSRegularExpression(pattern: "^([ \\t]*)([-*+•]|\\d{1,3}[.)])[ \\t]+", options: .anchorsMatchLines)
    private static let bold = try! NSRegularExpression(pattern: "\\*\\*([^*\\n]+?)\\*\\*")
    private static let code = try! NSRegularExpression(pattern: "`[^`\\n]+`")
    private static let placeholder = try! NSRegularExpression(
        pattern: "\\$\\{[A-Za-z_][A-Za-z0-9_]*\\}|\\$[A-Za-z_][A-Za-z0-9_]*|\\{[A-Za-z_][A-Za-z0-9_]*\\}")

    static func style(_ view: NSTextView, fontSize: CGFloat) {
        guard let storage = view.textStorage else { return }
        let text = storage.string as NSString
        let whole = NSRange(location: 0, length: text.length)
        let body = NSFont.systemFont(ofSize: fontSize)
        let base = paragraph(indent: 0, spacingBefore: 0)
        let baseAttributes: [NSAttributedString.Key: Any] = [
            .font: body, .foregroundColor: NSColor.labelColor, .paragraphStyle: base,
        ]

        storage.beginEditing()
        storage.setAttributes(baseAttributes, range: whole)

        for match in heading.matches(in: storage.string, range: whole) {
            let level = match.range(at: 1).length
            let size = fontSize + (level == 1 ? 4 : level == 2 ? 2.5 : 1)
            storage.addAttributes([
                .font: NSFont.systemFont(ofSize: size, weight: .semibold),
                .paragraphStyle: paragraph(indent: 0, spacingBefore: 4),
            ], range: match.range)
            storage.addAttribute(.foregroundColor, value: NSColor.tertiaryLabelColor,
                                 range: NSRange(location: match.range.location, length: level))
        }

        for match in listItem.matches(in: storage.string, range: whole) {
            let markerRange = match.range
            let prefix = text.substring(with: markerRange) as NSString
            let indent = ceil(prefix.size(withAttributes: [.font: body]).width)
            let line = text.paragraphRange(for: NSRange(location: markerRange.location, length: 0))
            storage.addAttribute(.paragraphStyle, value: paragraph(indent: indent, spacingBefore: 2), range: line)
            storage.addAttribute(.foregroundColor, value: NSColor.secondaryLabelColor, range: match.range(at: 2))
        }

        for match in bold.matches(in: storage.string, range: whole) {
            storage.addAttribute(.font, value: NSFont.systemFont(ofSize: fontSize, weight: .semibold), range: match.range(at: 1))
            for marker in [NSRange(location: match.range.location, length: 2),
                           NSRange(location: NSMaxRange(match.range) - 2, length: 2)] {
                storage.addAttribute(.foregroundColor, value: NSColor.tertiaryLabelColor, range: marker)
            }
        }

        for match in code.matches(in: storage.string, range: whole) {
            storage.addAttributes([
                .font: NSFont.monospacedSystemFont(ofSize: fontSize - 1, weight: .regular),
                .backgroundColor: NSColor.quaternaryLabelColor.withAlphaComponent(0.12),
            ], range: match.range)
        }

        for match in placeholder.matches(in: storage.string, range: whole) {
            storage.addAttributes([
                .font: NSFont.monospacedSystemFont(ofSize: fontSize - 0.5, weight: .medium),
                .foregroundColor: NSColor.controlAccentColor,
                .backgroundColor: NSColor.controlAccentColor.withAlphaComponent(0.10),
            ], range: match.range)
        }
        storage.endEditing()

        // Not view.font: that setter restyles the whole text in one font.
        view.typingAttributes = baseAttributes
    }

    private static func paragraph(indent: CGFloat, spacingBefore: CGFloat) -> NSParagraphStyle {
        let style = NSMutableParagraphStyle()
        style.lineSpacing = 4
        style.paragraphSpacing = 4
        style.paragraphSpacingBefore = spacingBefore
        style.headIndent = indent
        return style
    }
}
