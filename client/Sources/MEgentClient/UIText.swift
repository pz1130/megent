import Foundation

/// 界面上的固定文字。不用 String(localized:)：它查 Bundle.main，而 SwiftPM 把文字放在资源包里；它也只跟系统语言走。
enum UIText {
    static func t(_ key: String, _ lang: String) -> String {
        for candidate in [lang, "zh-Hans"] {
            guard let path = Bundle.module.path(forResource: candidate, ofType: "lproj"),
                  let bundle = Bundle(path: path) else { continue }
            let value = bundle.localizedString(forKey: key, value: key, table: nil)
            if value != key { return value }
        }
        return key
    }
}

import SwiftUI

/// SwiftUI 的 State 属性包装。只有命令行工具链（没有 Xcode）时，这一版 SDK 把 `@State` 解析成宏，
/// 宏插件 SwiftUIMacros 却只随 Xcode 提供，编不过；用类型别名直接引用属性包装本身，行为一样。
typealias UIState = SwiftUI.State
