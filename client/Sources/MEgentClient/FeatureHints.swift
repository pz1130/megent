import SwiftUI

/// 「设置 → 管理」里的「显示功能说明」开关（只存在这台 Mac 上，默认开）。
/// 关掉后，各处讲「这个功能是干什么的」的灰色说明字一起隐藏；状态、报错、空列表提示照常显示。
enum FeatureHints {
    static let key = "ui.showFeatureHints"
}

private struct FeatureHintModifier: ViewModifier {
    @AppStorage(FeatureHints.key) private var show = true

    @ViewBuilder
    func body(content: Content) -> some View {
        if show { content }
    }
}

extension View {
    /// 这段字是功能说明：「显示功能说明」关掉时不显示、也不占位置。
    func featureHint() -> some View {
        modifier(FeatureHintModifier())
    }
}
