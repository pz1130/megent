import SwiftUI

// 模型供应商"登机牌"卡片（2026-11-25）。
// 参考 Kokonut UI 的 Boarding pass（MIT，@dorianbaffier）：上半信息、虚线撕口和两侧半圆缺口、下半条形码存根；
// 数值变了时，只有变了的字符逐个翻滚（0.32 秒，每个错开 0.06 秒，缓动 0.23,1,0.32,1），
// 新值变橙，旧值带删除线留在下面（0.24 秒，延迟 0.25 秒）；状态标签和底部一行换字时淡入上移（0.22 秒）。
// 颜色、字体、圆角用客户端自己的。

private let ticketEase = Animation.timingCurve(0.23, 1, 0.32, 1, duration: 0.32)
private let notchRadius: CGFloat = 10
private let ticketCorner: CGFloat = 16

/// 卡片要显示的内容（由设置页从 ProviderRow 和设置里拼好）。
struct ProviderTicketData: Equatable {
    enum Status: Equatable { case keySaved, noKey, switching }

    var kindName: String
    var providerId: String
    var code: String                 // 左边大字：编号大写
    var fromLine: String             // 左下小字：接口来源
    var usage: String                // 右边大字：干活用 / 后台用 / 两用 / 未用
    var model: String                // 右下小字：分配到的模型名
    var context: String
    var inputPrice: String
    var outputPrice: String
    var currency: String
    var note: String
    var status: Status
}

struct ProviderTicket: View {
    let data: ProviderTicketData
    let labels: Labels
    var action: () -> Void = {}

    struct Labels {
        var keySaved: String
        var noKey: String
        var switching: String
        var context: String
        var input: String
        var output: String
        var currency: String
        var idLabel: String
    }

    @Environment(\.accessibilityReduceMotion) private var reduceMotion
    @UIState private var issued: ProviderTicketData?        // 这张卡第一次出现时的样子：判断"改过"的基准
    @UIState private var tearY: CGFloat = 0
    @UIState private var hovered = false

    var body: some View {
        let base = issued ?? data
        let shape = TicketShape(notchY: tearY, notch: notchRadius, corner: ticketCorner)

        Button(action: action) {
            VStack(spacing: 0) {
                VStack(alignment: .leading, spacing: 0) {
                    header
                    route(base: base).padding(.top, 18)
                    fields(base: base).padding(.top, 16)
                    noteLine.padding(.top, 6)
                }
                .padding(18)

                // 撕口：两侧缺口之间的虚线
                Line()
                    .stroke(WorkspaceStyle.line, style: StrokeStyle(lineWidth: 1.5, dash: [5, 4]))
                    .frame(height: 1.5)
                    .padding(.horizontal, 16)
                    .onGeometryChange(for: CGFloat.self, of: { $0.frame(in: .named("ticket")).midY }) { tearY = $0 }

                stub.padding(18)
            }
            .coordinateSpace(name: "ticket")
            .background(WorkspaceStyle.surface, in: shape)
            .clipShape(shape)
            .overlay {
                shape.stroke(hovered ? WorkspaceStyle.lineStrong : WorkspaceStyle.line, lineWidth: 0.75)
                    .allowsHitTesting(false)
            }
            .contentShape(shape)
        }
        .buttonStyle(.plain)
        .onHover { hovered = $0 }
        .onAppear { if issued == nil { issued = data } }
        .accessibilityElement(children: .combine)
        .accessibilityAddTraits(.isButton)
    }

    // MARK: 上半

    private var header: some View {
        HStack(spacing: 8) {
            ZStack {
                Circle().fill(WorkspaceStyle.ink)
                Image(systemName: "cpu")
                    .font(.system(size: 11, weight: .semibold))
                    .foregroundStyle(WorkspaceStyle.onInk)
            }
            .frame(width: 24, height: 24)
            .accessibilityHidden(true)
            Text(data.kindName)
                .font(.system(size: 13.5, weight: .medium))
                .lineLimit(1)
            Text(data.providerId)
                .font(.system(size: 13.5))
                .foregroundStyle(.secondary)
                .lineLimit(1)
            Spacer(minLength: 6)
            statusPill
        }
    }

    private var statusPill: some View {
        let (label, tone): (String, Color) = switch data.status {
        case .keySaved: (labels.keySaved, .green)
        case .noKey: (labels.noKey, .red)
        case .switching: (labels.switching, .blue)
        }
        return ZStack {
            Text(label)
                .id(label)
                .transition(.asymmetric(insertion: .offset(y: 8).combined(with: .opacity),
                                        removal: .offset(y: -8).combined(with: .opacity)))
        }
        .font(.system(size: 11, weight: .medium))
        .foregroundStyle(tone)
        .padding(.horizontal, 10)
        .frame(height: 24)
        .background(tone.opacity(0.12), in: Capsule())
        .clipShape(Capsule())
        .animation(reduceMotion ? nil : .timingCurve(0.23, 1, 0.32, 1, duration: 0.22), value: label)
        .animation(reduceMotion ? nil : .easeOut(duration: 0.3), value: data.status)
    }

    private func route(base: ProviderTicketData) -> some View {
        HStack(alignment: .bottom, spacing: 12) {
            VStack(alignment: .leading, spacing: 2) {
                Text(data.code)
                    .font(.system(size: 32, weight: .semibold))
                    .tracking(-0.5)
                    .lineLimit(1)
                    .fixedSize()
                Text(data.fromLine)
                    .font(.system(size: 12))
                    .foregroundStyle(.secondary)
                    .lineLimit(1)
            }
            .layoutPriority(1)

            HStack(spacing: 6) {
                Line().stroke(WorkspaceStyle.lineStrong, style: StrokeStyle(lineWidth: 1, dash: [3, 3])).frame(height: 1)
                Image(systemName: "airplane")
                    .font(.system(size: 11))
                    .foregroundStyle(.tertiary)
                Line().stroke(WorkspaceStyle.lineStrong, style: StrokeStyle(lineWidth: 1, dash: [3, 3])).frame(height: 1)
            }
            .frame(minWidth: 24, maxWidth: .infinity)
            .padding(.bottom, 22)
            .layoutPriority(-1)

            VStack(alignment: .trailing, spacing: 2) {
                FlapText(value: data.usage, font: .system(size: 32, weight: .semibold),
                         color: data.usage == base.usage ? WorkspaceStyle.ink : .orange)
                    .fixedSize()
                FlapText(value: data.model.isEmpty ? "—" : data.model, font: .system(size: 12),
                         color: data.model == base.model ? .secondary : .orange)
                    .lineLimit(1)
            }
            .layoutPriority(1)
        }
    }

    private func fields(base: ProviderTicketData) -> some View {
        HStack(alignment: .top, spacing: 10) {
            TicketField(label: labels.context, value: data.context, previous: base.context)
            TicketField(label: labels.input, value: data.inputPrice, previous: base.inputPrice)
            TicketField(label: labels.output, value: data.outputPrice, previous: base.outputPrice)
            TicketField(label: labels.currency, value: data.currency, previous: base.currency)
        }
    }

    private var noteLine: some View {
        ZStack(alignment: .leading) {
            Text(data.note)
                .id(data.note)
                .transition(.asymmetric(insertion: .offset(y: 4).combined(with: .opacity),
                                        removal: .offset(y: -4).combined(with: .opacity)))
        }
        .font(.system(size: 12))
        .foregroundStyle(.secondary)
        .lineLimit(1)
        .frame(maxWidth: .infinity, minHeight: 16, alignment: .leading)
        .clipped()
        .animation(reduceMotion ? nil : .timingCurve(0.23, 1, 0.32, 1, duration: 0.22), value: data.note)
    }

    // MARK: 下半（存根）

    private var stub: some View {
        HStack(spacing: 16) {
            Barcode(seed: data.providerId + data.kindName)
                .fill(WorkspaceStyle.ink)
                .frame(height: 36)
                .frame(maxWidth: .infinity)
                .accessibilityHidden(true)
            VStack(alignment: .trailing, spacing: 1) {
                Text(labels.idLabel)
                    .font(.system(size: 11))
                    .foregroundStyle(.secondary)
                Text(data.providerId)
                    .font(.system(size: 13.5, weight: .medium))
                    .lineLimit(1)
            }
            .frame(maxWidth: 160, alignment: .trailing)
        }
    }
}

/// 一格：小标签 + 会翻滚的值；改过时值变橙、旧值带删除线留在下面。
private struct TicketField: View {
    let label: String
    let value: String
    let previous: String
    @Environment(\.accessibilityReduceMotion) private var reduceMotion

    var body: some View {
        let changed = previous != value
        VStack(alignment: .leading, spacing: 1) {
            Text(label)
                .font(.system(size: 11))
                .foregroundStyle(.secondary)
                .lineLimit(1)
            FlapText(value: value.isEmpty ? "—" : value,
                     font: .system(size: 18, weight: .semibold).monospacedDigit(),
                     color: changed ? .orange : WorkspaceStyle.ink)
                .lineLimit(1)
            ZStack(alignment: .leading) {
                if changed {
                    Text(previous.isEmpty ? "—" : previous)
                        .font(.system(size: 11).monospacedDigit())
                        .strikethrough(color: .secondary.opacity(0.7))
                        .foregroundStyle(.tertiary)
                        .transition(.asymmetric(insertion: .offset(y: -4).combined(with: .opacity), removal: .opacity))
                }
            }
            .frame(height: 15, alignment: .leading)
            .animation(reduceMotion ? nil : .timingCurve(0.23, 1, 0.32, 1, duration: 0.24).delay(0.25), value: changed)
        }
        .frame(maxWidth: .infinity, alignment: .leading)
        .accessibilityElement(children: .combine)
    }
}

/// 只翻滚变了的字符，从左到右依次错开，像机场的翻牌屏。
struct FlapText: View {
    let value: String
    let font: Font
    let color: Color
    @UIState private var was: String?
    @Environment(\.accessibilityReduceMotion) private var reduceMotion

    var body: some View {
        let chars = Array(value)
        let old = was.map(Array.init)
        let delays: [Double] = {
            var order = 0
            return chars.indices.map { i in
                guard let old, i >= old.count || old[i] != chars[i] else { return 0 }
                defer { order += 1 }
                return Double(order) * 0.06
            }
        }()
        HStack(spacing: 0) {
            ForEach(chars.indices, id: \.self) { i in
                let ch = String(chars[i])
                ZStack {
                    Text(ch)
                        .id(ch)
                        .transition(.asymmetric(insertion: .move(edge: .top).combined(with: .opacity),
                                                removal: .move(edge: .bottom).combined(with: .opacity)))
                }
                .clipped()
                .animation(reduceMotion ? nil : ticketEase.delay(delays[i]), value: ch)
            }
        }
        .font(font)
        .foregroundStyle(color)
        .animation(reduceMotion ? nil : .easeOut(duration: 0.3), value: color)
        .onChange(of: value) { old, _ in was = old }
        .accessibilityElement(children: .ignore)
        .accessibilityLabel(value)
    }
}

/// 圆角矩形，两侧在撕口高度各挖一个半圆缺口。
struct TicketShape: Shape {
    var notchY: CGFloat
    var notch: CGFloat
    var corner: CGFloat

    func path(in rect: CGRect) -> Path {
        var p = Path(roundedRect: rect, cornerRadius: corner, style: .continuous)
        guard notchY > notch, notchY < rect.height - notch else { return p }
        var cut = Path()
        cut.addEllipse(in: CGRect(x: rect.minX - notch, y: notchY - notch, width: notch * 2, height: notch * 2))
        cut.addEllipse(in: CGRect(x: rect.maxX - notch, y: notchY - notch, width: notch * 2, height: notch * 2))
        p = p.subtracting(cut)
        return p
    }
}

private struct Line: Shape {
    func path(in rect: CGRect) -> Path {
        var p = Path()
        p.move(to: CGPoint(x: rect.minX, y: rect.midY))
        p.addLine(to: CGPoint(x: rect.maxX, y: rect.midY))
        return p
    }
}

/// 按编号生成的条形码，每个服务商一张固定的（算法同原版：种子 7、×31 取模，再按 16807 一步步生成 1–3 宽的条和缝）。
private struct Barcode: Shape {
    let seed: String

    func path(in rect: CGRect) -> Path {
        var n: Int64 = 7
        for c in seed.unicodeScalars { n = (n * 31 + Int64(c.value)) % 2_147_483_647 }
        var p = Path()
        var x: Int64 = 0
        let unit = rect.width / 200
        while x < 200 {
            n = (n * 16_807) % 2_147_483_647
            let w = 1 + n % 3
            n = (n * 16_807) % 2_147_483_647
            let gap = 1 + n % 3
            p.addRect(CGRect(x: rect.minX + CGFloat(x) * unit, y: rect.minY, width: CGFloat(w) * unit, height: rect.height))
            x += w + gap
        }
        return p
    }
}
