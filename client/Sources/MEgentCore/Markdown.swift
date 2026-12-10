import Foundation

// Agent replies are markdown. This reads the subset chat models actually write, line by line,
// so the client can lay it out instead of showing **, ## and - verbatim.

public struct MarkdownListItem: Equatable, Sendable {
    /// "1." for numbered items, nil for bullets.
    public var marker: String?
    public var level: Int
    public var text: String

    public init(marker: String?, level: Int, text: String) {
        self.marker = marker
        self.level = level
        self.text = text
    }
}

public enum MarkdownBlock: Equatable, Sendable {
    case heading(level: Int, text: String)
    case paragraph(String)
    case list([MarkdownListItem])
    case quote(String)
    case code(language: String, text: String)
    case math(String)
    case table(header: [String], rows: [[String]])
    case rule
}

public enum MarkdownBlocks {
    public static func parse(_ text: String) -> [MarkdownBlock] {
        let lines = text.replacingOccurrences(of: "\r\n", with: "\n").components(separatedBy: "\n")
        var blocks: [MarkdownBlock] = []
        var paragraph: [String] = []
        var items: [MarkdownListItem] = []
        var indents: [Int] = []
        var quote: [String] = []
        var index = 0

        func flushParagraph() {
            if !paragraph.isEmpty { blocks.append(.paragraph(paragraph.joined(separator: "\n"))) }
            paragraph = []
        }
        func flushList() {
            if !items.isEmpty { blocks.append(.list(items)) }
            items = []
            indents = []
        }
        func flushQuote() {
            if !quote.isEmpty { blocks.append(.quote(quote.joined(separator: "\n"))) }
            quote = []
        }
        func flushAll() { flushParagraph(); flushList(); flushQuote() }

        while index < lines.count {
            let line = lines[index]
            let trimmed = line.trimmingCharacters(in: .whitespaces)

            if trimmed.isEmpty {
                flushParagraph()
                flushQuote()
                // A blank line between two items keeps them in one list.
                if !items.isEmpty, !nextNonBlankIsListItem(lines, after: index) { flushList() }
                index += 1
                continue
            }

            if trimmed.hasPrefix("```") || trimmed.hasPrefix("~~~") {
                flushAll()
                let fence = String(trimmed.prefix(3))
                let language = trimmed.dropFirst(3).trimmingCharacters(in: .whitespaces)
                var body: [String] = []
                index += 1
                while index < lines.count, !lines[index].trimmingCharacters(in: .whitespaces).hasPrefix(fence) {
                    body.append(lines[index])
                    index += 1
                }
                blocks.append(.code(language: language, text: body.joined(separator: "\n")))
                index += 1
                continue
            }

            if let math = mathOpening(trimmed) {
                flushAll()
                if let single = math.single {
                    blocks.append(.math(single))
                    index += 1
                    continue
                }
                var body: [String] = math.rest.isEmpty ? [] : [math.rest]
                index += 1
                while index < lines.count {
                    let current = lines[index].trimmingCharacters(in: .whitespaces)
                    index += 1
                    if current.hasSuffix(math.close) {
                        let head = String(current.dropLast(math.close.count))
                        if !head.trimmingCharacters(in: .whitespaces).isEmpty { body.append(head) }
                        break
                    }
                    body.append(current)
                }
                blocks.append(.math(body.joined(separator: "\n")))
                continue
            }

            if let heading = headingOf(trimmed) {
                flushAll()
                blocks.append(heading)
                index += 1
                continue
            }

            if isRule(trimmed) {
                flushAll()
                blocks.append(.rule)
                index += 1
                continue
            }

            if trimmed.hasPrefix(">") {
                flushParagraph()
                flushList()
                var body = trimmed.dropFirst()
                if body.hasPrefix(" ") { body = body.dropFirst() }
                quote.append(String(body))
                index += 1
                continue
            }
            flushQuote()

            if trimmed.hasPrefix("|"), index + 1 < lines.count, isTableSeparator(lines[index + 1]) {
                flushAll()
                let header = cells(of: trimmed)
                var rows: [[String]] = []
                index += 2
                while index < lines.count {
                    let row = lines[index].trimmingCharacters(in: .whitespaces)
                    guard row.hasPrefix("|") else { break }
                    var values = cells(of: row)
                    if values.count < header.count { values += Array(repeating: "", count: header.count - values.count) }
                    rows.append(Array(values.prefix(header.count)))
                    index += 1
                }
                blocks.append(.table(header: header, rows: rows))
                continue
            }

            if let item = listItem(line) {
                flushParagraph()
                while let last = indents.last, item.indent < last { indents.removeLast() }
                if indents.last != item.indent { indents.append(item.indent) }
                items.append(MarkdownListItem(marker: item.marker, level: indents.count - 1, text: item.text))
                index += 1
                continue
            }

            if !items.isEmpty, leadingSpaces(line) >= 2 {
                items[items.count - 1].text += "\n" + trimmed
                index += 1
                continue
            }
            flushList()
            paragraph.append(trimmed)
            index += 1
        }
        flushAll()
        return blocks
    }

    private static func nextNonBlankIsListItem(_ lines: [String], after index: Int) -> Bool {
        var next = index + 1
        while next < lines.count, lines[next].trimmingCharacters(in: .whitespaces).isEmpty { next += 1 }
        return next < lines.count && listItem(lines[next]) != nil
    }

    private static func headingOf(_ trimmed: String) -> MarkdownBlock? {
        let hashes = trimmed.prefix { $0 == "#" }.count
        guard (1...6).contains(hashes) else { return nil }
        let rest = trimmed.dropFirst(hashes)
        guard rest.isEmpty || rest.hasPrefix(" ") else { return nil }
        var text = rest.trimmingCharacters(in: .whitespaces)
        while text.hasSuffix("#") { text.removeLast() }
        return .heading(level: hashes, text: text.trimmingCharacters(in: .whitespaces))
    }

    private static func isRule(_ trimmed: String) -> Bool {
        let compact = trimmed.replacingOccurrences(of: " ", with: "")
        guard compact.count >= 3, let first = compact.first, "-*_".contains(first) else { return false }
        return compact.allSatisfy { $0 == first }
    }

    private static func mathOpening(_ trimmed: String) -> (single: String?, rest: String, close: String)? {
        for (open, close) in [("$$", "$$"), ("\\[", "\\]")] where trimmed.hasPrefix(open) {
            let rest = String(trimmed.dropFirst(open.count))
            if rest.count >= close.count, rest.hasSuffix(close) {
                return (String(rest.dropLast(close.count)).trimmingCharacters(in: .whitespaces), "", close)
            }
            return (nil, rest.trimmingCharacters(in: .whitespaces), close)
        }
        return nil
    }

    private static func isTableSeparator(_ line: String) -> Bool {
        let trimmed = line.trimmingCharacters(in: .whitespaces)
        guard trimmed.contains("-"), trimmed.contains("|") || trimmed.hasPrefix("-") || trimmed.hasPrefix(":") else { return false }
        return trimmed.allSatisfy { "|-: ".contains($0) }
    }

    private static func cells(of row: String) -> [String] {
        var body = Substring(row)
        if body.hasPrefix("|") { body = body.dropFirst() }
        if body.hasSuffix("|"), !body.hasSuffix("\\|") { body = body.dropLast() }
        var cells: [String] = []
        var current = ""
        var escaped = false
        for character in body {
            if escaped {
                current.append(character == "|" ? "|" : "\\" + String(character))
                escaped = false
            } else if character == "\\" {
                escaped = true
            } else if character == "|" {
                cells.append(current.trimmingCharacters(in: .whitespaces))
                current = ""
            } else {
                current.append(character)
            }
        }
        if escaped { current.append("\\") }
        cells.append(current.trimmingCharacters(in: .whitespaces))
        return cells
    }

    private static func leadingSpaces(_ line: String) -> Int {
        var count = 0
        for character in line {
            if character == " " { count += 1 } else if character == "\t" { count += 4 } else { break }
        }
        return count
    }

    private static func listItem(_ line: String) -> (indent: Int, marker: String?, text: String)? {
        let indent = leadingSpaces(line)
        let body = line.drop { $0 == " " || $0 == "\t" }
        if let first = body.first, "-*+•".contains(first) {
            let rest = body.dropFirst()
            guard rest.hasPrefix(" ") else { return nil }
            let text = rest.trimmingCharacters(in: .whitespaces)
            // "- [ ] task" boxes read better as plain bullets with the box drawn as text.
            if text.hasPrefix("[ ] ") { return (indent, "☐", String(text.dropFirst(4))) }
            if text.hasPrefix("[x] ") || text.hasPrefix("[X] ") { return (indent, "☑", String(text.dropFirst(4))) }
            return (indent, nil, text)
        }
        let digits = body.prefix { $0.isASCII && $0.isNumber }
        guard !digits.isEmpty, digits.count <= 3 else { return nil }
        let after = body.dropFirst(digits.count)
        guard let delimiter = after.first, delimiter == "." || delimiter == ")" || delimiter == "、" else { return nil }
        let rest = after.dropFirst()
        guard rest.hasPrefix(" ") || delimiter == "、" else { return nil }
        let text = rest.trimmingCharacters(in: .whitespaces)
        guard !text.isEmpty else { return nil }
        return (indent, digits + ".", text)
    }
}

// MARK: - Inline

public struct MarkdownStyle: OptionSet, Hashable, Sendable {
    public let rawValue: Int
    public init(rawValue: Int) { self.rawValue = rawValue }
    public static let bold = MarkdownStyle(rawValue: 1)
    public static let italic = MarkdownStyle(rawValue: 2)
    public static let code = MarkdownStyle(rawValue: 4)
    public static let strike = MarkdownStyle(rawValue: 8)
    public static let math = MarkdownStyle(rawValue: 16)
}

public struct MarkdownRun: Equatable, Sendable {
    public var text: String
    public var style: MarkdownStyle
    public var link: String?

    public init(text: String, style: MarkdownStyle = [], link: String? = nil) {
        self.text = text
        self.style = style
        self.link = link
    }
}

/// Bold, italic, code, strike, links and inline math, paired by hand: CommonMark's flanking rules
/// leave ** unclosed next to Chinese punctuation (**“引号”**后面), which models write all the time.
public enum MarkdownInline {
    public static func parse(_ text: String) -> [MarkdownRun] {
        var runs: [MarkdownRun] = []
        parse(Array(text), style: [], into: &runs)
        return runs
    }

    private static let pairs: [String: MarkdownStyle] = ["**": .bold, "__": .bold, "~~": .strike]
    private static let escapable = Set("\\`*_{}[]()#+-.!|~$>")
    private static let urlStops = Set(" \t\n)）]】，。、；：！？」』\"'<>")

    private static func parse(_ chars: [Character], style: MarkdownStyle, into runs: inout [MarkdownRun]) {
        var plain = ""
        var index = 0

        func emit(_ run: MarkdownRun) {
            if let last = runs.last, last.style == run.style, last.link == nil, run.link == nil {
                runs[runs.count - 1].text += run.text
            } else if !run.text.isEmpty {
                runs.append(run)
            }
        }
        func flush() {
            if !plain.isEmpty { emit(MarkdownRun(text: plain, style: style)) }
            plain = ""
        }
        func find(_ token: String, from start: Int) -> Int? {
            let pattern = Array(token)
            var cursor = start
            while cursor + pattern.count <= chars.count {
                if chars[cursor] == "\\" { cursor += 2; continue }
                if Array(chars[cursor..<cursor + pattern.count]) == pattern { return cursor }
                cursor += 1
            }
            return nil
        }

        while index < chars.count {
            let character = chars[index]
            let next: Character? = index + 1 < chars.count ? chars[index + 1] : nil

            if character == "\\", let next, escapable.contains(next) {
                plain.append(next)
                index += 2
                continue
            }

            if character == "`" {
                let ticks = chars[index...].prefix { $0 == "`" }.count
                let fence = String(repeating: "`", count: ticks)
                if let close = findLiteral(fence, in: chars, from: index + ticks) {
                    flush()
                    let body = String(chars[(index + ticks)..<close]).trimmingCharacters(in: .whitespaces)
                    emit(MarkdownRun(text: body, style: style.union(.code)))
                    index = close + ticks
                    continue
                }
                plain += fence
                index += ticks
                continue
            }

            if let next, let added = pairs[String([character, next])],
               let close = find(String([character, next]), from: index + 2), close > index + 2 {
                flush()
                parse(Array(chars[(index + 2)..<close]), style: style.union(added), into: &runs)
                index = close + 2
                continue
            }

            if character == "*", let next, next != " ", next != "*",
               let close = find("*", from: index + 1), chars[close - 1] != " ",
               close + 1 >= chars.count || chars[close + 1] != "*" {
                flush()
                parse(Array(chars[(index + 1)..<close]), style: style.union(.italic), into: &runs)
                index = close + 1
                continue
            }

            if character == "[", let link = linkAt(chars, index) {
                flush()
                var inner: [MarkdownRun] = []
                parse(Array(link.label), style: style, into: &inner)
                for var run in inner {
                    run.link = link.url
                    runs.append(run)
                }
                index = link.end
                continue
            }

            if character == "h", let url = bareURL(chars, index) {
                flush()
                runs.append(MarkdownRun(text: url, style: style, link: url))
                index += url.count
                continue
            }

            if character == "$", let close = mathEnd(chars, index) {
                flush()
                emit(MarkdownRun(text: String(chars[(index + 1)..<close]), style: style.union(.math)))
                index = close + 1
                continue
            }

            plain.append(character)
            index += 1
        }
        flush()
    }

    private static func findLiteral(_ token: String, in chars: [Character], from start: Int) -> Int? {
        let pattern = Array(token)
        var cursor = start
        while cursor + pattern.count <= chars.count {
            if Array(chars[cursor..<cursor + pattern.count]) == pattern { return cursor }
            cursor += 1
        }
        return nil
    }

    private static func linkAt(_ chars: [Character], _ start: Int) -> (label: String, url: String, end: Int)? {
        var depth = 0
        var cursor = start
        while cursor < chars.count {
            if chars[cursor] == "[" { depth += 1 }
            if chars[cursor] == "]" {
                depth -= 1
                if depth == 0 { break }
            }
            cursor += 1
        }
        guard cursor + 1 < chars.count, chars[cursor + 1] == "(",
              let close = chars[(cursor + 2)...].firstIndex(of: ")") else { return nil }
        let url = String(chars[(cursor + 2)..<close]).trimmingCharacters(in: .whitespaces)
        guard !url.isEmpty, !url.contains(" ") else { return nil }
        return (String(chars[(start + 1)..<cursor]), url, close + 1)
    }

    private static func bareURL(_ chars: [Character], _ start: Int) -> String? {
        let rest = String(chars[start..<min(chars.count, start + 8)])
        guard rest.hasPrefix("https://") || rest.hasPrefix("http://") else { return nil }
        var end = start
        while end < chars.count, !urlStops.contains(chars[end]), !isCJK(chars[end]) { end += 1 }
        while end > start, ".,;:!?".contains(chars[end - 1]) { end -= 1 }
        let url = String(chars[start..<end])
        return url.count > 8 ? url : nil
    }

    private static func isCJK(_ character: Character) -> Bool {
        character.unicodeScalars.contains { (0x3000...0x9FFF).contains($0.value) || (0xFF00...0xFFEF).contains($0.value) }
    }

    /// `$x^2$` is math; `$5 和 $10` is money: the body must not start or end with a space,
    /// must not start with a digit followed by a space-ended body, and no digit may follow the closing $.
    private static func mathEnd(_ chars: [Character], _ start: Int) -> Int? {
        guard start + 2 < chars.count, chars[start + 1] != " ", chars[start + 1] != "$" else { return nil }
        var cursor = start + 1
        while cursor < chars.count, chars[cursor] != "\n" {
            if chars[cursor] == "\\" { cursor += 2; continue }
            if chars[cursor] == "$" {
                guard chars[cursor - 1] != " " else { return nil }
                if cursor + 1 < chars.count, chars[cursor + 1].isNumber { return nil }
                return cursor
            }
            cursor += 1
        }
        return nil
    }
}

// MARK: - LaTeX

public struct LatexRun: Equatable, Sendable {
    public enum Position: Sendable { case normal, sup, sub }
    public var text: String
    public var position: Position

    public init(text: String, position: Position = .normal) {
        self.text = text
        self.position = position
    }
}

/// Turns the LaTeX models put in $$…$$ into readable text with raised and lowered parts.
/// Not a typesetter: fractions become a/b and unknown commands show their name.
public enum LatexText {
    public static func parse(_ source: String) -> [LatexRun] {
        var parser = Parser(chars: Array(source))
        let runs = parser.sequence(until: nil)
        return merge(runs)
    }

    public static func plain(_ source: String) -> String {
        flatten(parse(source))
    }

    static let symbols: [String: String] = [
        "alpha": "α", "beta": "β", "gamma": "γ", "delta": "δ", "epsilon": "ε", "varepsilon": "ε", "zeta": "ζ",
        "eta": "η", "theta": "θ", "vartheta": "ϑ", "iota": "ι", "kappa": "κ", "lambda": "λ", "mu": "μ",
        "nu": "ν", "xi": "ξ", "pi": "π", "rho": "ρ", "sigma": "σ", "tau": "τ", "upsilon": "υ", "phi": "φ",
        "varphi": "φ", "chi": "χ", "psi": "ψ", "omega": "ω",
        "Gamma": "Γ", "Delta": "Δ", "Theta": "Θ", "Lambda": "Λ", "Xi": "Ξ", "Pi": "Π", "Sigma": "Σ",
        "Phi": "Φ", "Psi": "Ψ", "Omega": "Ω",
        "to": "→", "rightarrow": "→", "leftarrow": "←", "Rightarrow": "⇒", "Leftarrow": "⇐",
        "leftrightarrow": "↔", "Leftrightarrow": "⇔", "implies": "⇒", "iff": "⇔", "mapsto": "↦",
        "infty": "∞", "partial": "∂", "nabla": "∇", "pm": "±", "mp": "∓", "times": "×", "div": "÷",
        "cdot": "·", "cdots": "⋯", "ldots": "…", "dots": "…", "leq": "≤", "le": "≤", "geq": "≥", "ge": "≥",
        "neq": "≠", "ne": "≠", "approx": "≈", "equiv": "≡", "sim": "∼", "propto": "∝",
        "in": "∈", "notin": "∉", "subset": "⊂", "subseteq": "⊆", "supset": "⊃", "cup": "∪", "cap": "∩",
        "emptyset": "∅", "forall": "∀", "exists": "∃", "neg": "¬", "land": "∧", "lor": "∨",
        "sum": "∑", "prod": "∏", "int": "∫", "iint": "∬", "oint": "∮", "circ": "∘", "degree": "°",
        "angle": "∠", "perp": "⊥", "parallel": "∥", "lim": "lim", "log": "log", "ln": "ln",
        "sin": "sin", "cos": "cos", "tan": "tan", "exp": "exp", "max": "max", "min": "min",
        "langle": "⟨", "rangle": "⟩", "lfloor": "⌊", "rfloor": "⌋", "lceil": "⌈", "rceil": "⌉",
        "{": "{", "}": "}", "%": "%", "$": "$", "&": "&", "#": "#", "_": "_",
        ",": " ", ";": " ", ":": " ", "!": "", "quad": "  ", "qquad": "    ", " ": " ",
        "left": "", "right": "", "big": "", "Big": "", "bigg": "", "Bigg": "", "displaystyle": "",
        "\\": "\n",
    ]
    static let operators: Set<String> = ["lim", "sum", "prod", "int", "iint", "oint", "max", "min"]
    static let textCommands: Set<String> = ["text", "mathrm", "mathbf", "mathit", "mathsf", "mathcal",
                                            "mathbb", "operatorname", "textbf", "textit", "boldsymbol"]

    private static let superscripts: [Character: Character] = [
        "0": "⁰", "1": "¹", "2": "²", "3": "³", "4": "⁴", "5": "⁵", "6": "⁶", "7": "⁷", "8": "⁸", "9": "⁹",
        "+": "⁺", "-": "⁻", "−": "⁻", "=": "⁼", "(": "⁽", ")": "⁾", "n": "ⁿ", "i": "ⁱ",
    ]
    private static let subscripts: [Character: Character] = [
        "0": "₀", "1": "₁", "2": "₂", "3": "₃", "4": "₄", "5": "₅", "6": "₆", "7": "₇", "8": "₈", "9": "₉",
        "+": "₊", "-": "₋", "−": "₋", "=": "₌", "(": "₍", ")": "₎",
    ]

    static func flatten(_ runs: [LatexRun]) -> String {
        runs.map { run in
            switch run.position {
            case .normal: return run.text
            case .sup:
                if let mapped = map(run.text, superscripts) { return mapped }
                return run.text.count == 1 ? "^" + run.text : "^(" + run.text + ")"
            case .sub:
                if let mapped = map(run.text, subscripts) { return mapped }
                return run.text.count == 1 ? "_" + run.text : "_(" + run.text + ")"
            }
        }.joined()
    }

    private static func map(_ text: String, _ table: [Character: Character]) -> String? {
        var out = ""
        for character in text {
            guard let mapped = table[character] else { return nil }
            out.append(mapped)
        }
        return out.isEmpty ? nil : out
    }

    private static func merge(_ runs: [LatexRun]) -> [LatexRun] {
        var merged: [LatexRun] = []
        for run in runs where !run.text.isEmpty {
            if let last = merged.last, last.position == run.position {
                merged[merged.count - 1].text += run.text
            } else {
                merged.append(run)
            }
        }
        return merged
    }

    private static func atomic(_ text: String) -> Bool {
        text.count <= 1 || text.allSatisfy { $0.isLetter || $0.isNumber || $0 == "." }
    }

    private struct Parser {
        let chars: [Character]
        var index = 0
        var scriptDepth = 0

        mutating func sequence(until close: Character?) -> [LatexRun] {
            var runs: [LatexRun] = []
            while index < chars.count {
                let character = chars[index]
                if let close, character == close { index += 1; break }
                switch character {
                case "{":
                    index += 1
                    runs += sequence(until: "}")
                case "^", "_":
                    runs.append(script())
                case "\\":
                    let name = commandName()
                    runs += command(name)
                    guard LatexText.operators.contains(name) else { continue }
                    // lim_{h→0} f: keep the limits on the operator, then leave a gap before what follows.
                    while index < chars.count, chars[index] == "^" || chars[index] == "_" { runs.append(script()) }
                    if index < chars.count, chars[index] != " ", chars[index] != close { runs.append(LatexRun(text: " ")) }
                case " ", "\t", "\n":
                    index += 1
                    // Inside ^{…} and _{…} spaces are dropped (h\to 0 → h→0); elsewhere one is kept for reading.
                    if scriptDepth == 0, let last = runs.last, !last.text.hasSuffix(" ") { runs.append(LatexRun(text: " ")) }
                case "-":
                    index += 1
                    runs.append(LatexRun(text: "−"))
                case "&":
                    index += 1
                    runs.append(LatexRun(text: " "))
                default:
                    index += 1
                    runs.append(LatexRun(text: String(character)))
                }
            }
            return runs
        }

        mutating func script() -> LatexRun {
            let raised = chars[index] == "^"
            index += 1
            scriptDepth += 1
            defer { scriptDepth -= 1 }
            return LatexRun(text: LatexText.flatten(LatexText.merge(argument())), position: raised ? .sup : .sub)
        }

        mutating func commandName() -> String {
            index += 1
            guard index < chars.count else { return "" }
            if !chars[index].isLetter {
                defer { index += 1 }
                return String(chars[index])
            }
            var name = ""
            while index < chars.count, chars[index].isLetter {
                name.append(chars[index])
                index += 1
            }
            return name
        }

        /// One argument: a {group}, a \command, or a single character.
        mutating func argument() -> [LatexRun] {
            while index < chars.count, chars[index] == " " { index += 1 }
            guard index < chars.count else { return [] }
            if chars[index] == "{" {
                index += 1
                return sequence(until: "}")
            }
            if chars[index] == "\\" {
                let name = commandName()
                return command(name)
            }
            defer { index += 1 }
            return [LatexRun(text: chars[index] == "-" ? "−" : String(chars[index]))]
        }

        mutating func command(_ name: String) -> [LatexRun] {
            if name == "frac" || name == "dfrac" || name == "tfrac" {
                let top = LatexText.flatten(LatexText.merge(argument()))
                let bottom = LatexText.flatten(LatexText.merge(argument()))
                let wrap = { (text: String) in LatexText.atomic(text) ? text : "(" + text + ")" }
                return [LatexRun(text: wrap(top) + "/" + wrap(bottom))]
            }
            if name == "sqrt" {
                var degree = ""
                if index < chars.count, chars[index] == "[" {
                    index += 1
                    degree = LatexText.flatten(LatexText.merge(sequence(until: "]")))
                }
                let body = LatexText.flatten(LatexText.merge(argument()))
                let root = degree.isEmpty ? "√" : (LatexText.map(degree, LatexText.superscripts) ?? degree) + "√"
                return [LatexRun(text: root + (LatexText.atomic(body) ? body : "(" + body + ")"))]
            }
            if LatexText.textCommands.contains(name) {
                return argument()
            }
            if name == "begin" || name == "end" {
                _ = argument()
                return name == "end" ? [LatexRun(text: "\n")] : []
            }
            if let symbol = LatexText.symbols[name] { return [LatexRun(text: symbol)] }
            return [LatexRun(text: name)]
        }
    }
}
