import Foundation

public enum FramerError: Error, Sendable, Equatable {
    case lineTooLong
}

/// 一行一个 JSON 对象。按字节切行，所以跨块的 UTF-8 也不会被切坏。
public struct LineFramer: Sendable {
    public static let maxLine = 16 * 1024 * 1024        // 和控制服务的 MAX_LINE 一样，不含结尾换行
    private var buffer = Data()

    public init() {}

    /// 返回已经完整的行（不含 \n）；剩下的半行留着等下一次。
    public mutating func append(_ data: Data) throws -> [Data] {
        buffer.append(data)
        var lines: [Data] = []
        var start = buffer.startIndex
        while let nl = buffer[start...].firstIndex(of: 0x0A) {
            if nl - start > Self.maxLine { throw FramerError.lineTooLong }
            lines.append(Data(buffer[start..<nl]))
            start = nl + 1
        }
        buffer = Data(buffer[start...])
        if buffer.count > Self.maxLine { throw FramerError.lineTooLong }
        return lines
    }
}
