import Foundation

/// 设置页一块的输入：没改过就跟着服务端的值走；改过、还没存好（或者存的时候有一行出错）就留着，不被重读盖掉。
/// 存好以后重读回来的值和输入一样，又开始跟着服务端走。
public struct Draft<Value: Equatable & Sendable>: Sendable {
    public var value: Value
    private var base: Value

    public init(_ value: Value) { self.value = value; self.base = value }

    public var isEdited: Bool { value != base }

    public mutating func refresh(_ fresh: Value) {
        if !isEdited { value = fresh }
        base = fresh
    }

    /// 放弃改动，回到最后一次从设置读到的值。
    public mutating func revert() { value = base }
}

/// 控制服务 SECRET_NAME 里 model:、mail: 后面那一段的规则：[a-z0-9_-]{1,32}
public func isValidSecretSuffix(_ s: String) -> Bool {
    s.range(of: "^[a-z0-9_-]{1,32}$", options: .regularExpression) != nil
}
