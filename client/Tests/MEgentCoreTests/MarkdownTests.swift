import Testing
@testable import MEgentCore

// 聊天里 agent 的回复是 markdown；以前原样显示，**、##、- 全露在外面

@Test func headingsParagraphsAndRules() {
    let blocks = MarkdownBlocks.parse("## 鲁迅是谁\n\n本名周树人\n字豫才\n\n---\n\n结尾")
    #expect(blocks == [
        .heading(level: 2, text: "鲁迅是谁"),
        .paragraph("本名周树人\n字豫才"),
        .rule,
        .paragraph("结尾"),
    ])
}

@Test func listInterruptsParagraphWithoutBlankLine() {
    let blocks = MarkdownBlocks.parse("**生平主线**\n- 1902 年留日\n- 1909 年回国\n1. 启蒙\n2. 语言")
    #expect(blocks == [
        .paragraph("**生平主线**"),
        .list([
            MarkdownListItem(marker: nil, level: 0, text: "1902 年留日"),
            MarkdownListItem(marker: nil, level: 0, text: "1909 年回国"),
            MarkdownListItem(marker: "1.", level: 0, text: "启蒙"),
            MarkdownListItem(marker: "2.", level: 0, text: "语言"),
        ]),
    ])
}

@Test func nestedListsAndIndentedContinuation() {
    let blocks = MarkdownBlocks.parse("- a\n  - b\n    接着 b\n- c")
    #expect(blocks == [
        .list([
            MarkdownListItem(marker: nil, level: 0, text: "a"),
            MarkdownListItem(marker: nil, level: 1, text: "b\n接着 b"),
            MarkdownListItem(marker: nil, level: 0, text: "c"),
        ]),
    ])
}

@Test func unindentedLineAfterListStartsParagraph() {
    // 交付末尾的“本次记下 N 条”只隔一个换行接在正文后面，不能并进最后一个列表项
    let blocks = MarkdownBlocks.parse("- 物理\n- 经济\n本次记下 0 条")
    #expect(blocks == [
        .list([
            MarkdownListItem(marker: nil, level: 0, text: "物理"),
            MarkdownListItem(marker: nil, level: 0, text: "经济"),
        ]),
        .paragraph("本次记下 0 条"),
    ])
}

@Test func blankLineBetweenItemsKeepsOneList() {
    let blocks = MarkdownBlocks.parse("1. 一\n\n2. 二")
    #expect(blocks == [.list([
        MarkdownListItem(marker: "1.", level: 0, text: "一"),
        MarkdownListItem(marker: "2.", level: 0, text: "二"),
    ])])
}

@Test func quotesCodeAndMath() {
    let text = "> 横眉冷对千夫指，\n> 俯首甘为孺子牛。\n\n```python\nprint(1)\n\n# x\n```\n\n$$\n\\lim_{h\\to 0} h\n$$\n$$a+b$$"
    #expect(MarkdownBlocks.parse(text) == [
        .quote("横眉冷对千夫指，\n俯首甘为孺子牛。"),
        .code(language: "python", text: "print(1)\n\n# x"),
        .math("\\lim_{h\\to 0} h"),
        .math("a+b"),
    ])
}

@Test func unclosedFenceTakesTheRest() {
    #expect(MarkdownBlocks.parse("```\na\nb") == [.code(language: "", text: "a\nb")])
}

@Test func tables() {
    let text = "| 名字 | 年份 |\n|---|:---:|\n| 呐喊 | 1923 |\n| 彷徨 | 1926 | 多余 |\n| 野草 |"
    #expect(MarkdownBlocks.parse(text) == [
        .table(header: ["名字", "年份"], rows: [["呐喊", "1923"], ["彷徨", "1926"], ["野草", ""]]),
    ])
}

@Test func pipeLineWithoutSeparatorIsParagraph() {
    #expect(MarkdownBlocks.parse("| 不是表格 |") == [.paragraph("| 不是表格 |")])
}

@Test func inlineBoldCodeItalicLinkAroundChinesePunctuation() {
    // Apple 自带的 markdown 解析在 **“引号”**后面 这种中文标点旁边会失败
    let runs = MarkdownInline.parse("**“引号”**后面 `x*y` *斜* [链](https://a.b) ~~删~~")
    #expect(runs == [
        MarkdownRun(text: "“引号”", style: [.bold]),
        MarkdownRun(text: "后面 "),
        MarkdownRun(text: "x*y", style: [.code]),
        MarkdownRun(text: " "),
        MarkdownRun(text: "斜", style: [.italic]),
        MarkdownRun(text: " "),
        MarkdownRun(text: "链", link: "https://a.b"),
        MarkdownRun(text: " "),
        MarkdownRun(text: "删", style: [.strike]),
    ])
}

@Test func inlineNestingEscapesAndLooseStars() {
    #expect(MarkdownInline.parse("**粗 `c` 体** 2 * 3 \\*字\\* **没关") == [
        MarkdownRun(text: "粗 ", style: [.bold]),
        MarkdownRun(text: "c", style: [.bold, .code]),
        MarkdownRun(text: " 体", style: [.bold]),
        MarkdownRun(text: " 2 * 3 *字* **没关"),
    ])
}

@Test func bareLinksAndInlineMath() {
    #expect(MarkdownInline.parse("见 https://x.org/a。价格 $5 和 $10，公式 $x^2$") == [
        MarkdownRun(text: "见 "),
        MarkdownRun(text: "https://x.org/a", link: "https://x.org/a"),
        MarkdownRun(text: "。价格 $5 和 $10，公式 "),
        MarkdownRun(text: "x^2", style: [.math]),
    ])
}

@Test func latexBecomesReadableText() {
    #expect(LatexText.parse("\\lim_{h\\to 0}\\frac{f(x+h)-f(x)}{h}") == [
        LatexRun(text: "lim"),
        LatexRun(text: "h→0", position: .sub),
        LatexRun(text: " (f(x+h)−f(x))/h"),
    ])
    #expect(LatexText.parse("x^2 + \\alpha_i \\leq \\sqrt{y} \\cdot \\infty") == [
        LatexRun(text: "x"),
        LatexRun(text: "2", position: .sup),
        LatexRun(text: " + α"),
        LatexRun(text: "i", position: .sub),
        LatexRun(text: " ≤ √y · ∞"),
    ])
    #expect(LatexText.parse("\\int_0^1 \\text{d}x") == [
        LatexRun(text: "∫"),
        LatexRun(text: "0", position: .sub),
        LatexRun(text: "1", position: .sup),
        LatexRun(text: " dx"),
    ])
}
