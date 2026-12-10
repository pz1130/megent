import Foundation
import MEgentCore

/// 命令行开关：--probe（连上、读首页、按版本给退出码）和 --strings（打包后的 app 找得到自己的文字）。
enum Probe {
    static let timeoutNs: UInt64 = 10_000_000_000

    /// 0：版本一致；2：版本对不上；1：连不上或被拒绝
    static func run() async -> Int32 {
        // 总的期限：连接、读首页任何一步卡住，到点都按"连不上"退出（Task 34 的升级核对不能挂住）
        DispatchQueue.global().asyncAfter(deadline: .now() + .nanoseconds(Int(timeoutNs))) {
            FileHandle.standardError.write(Data("probe failed: timed out\n".utf8))
            exit(1)
        }
        let conn = ControlConnection()
        do {
            try await conn.connect()
            let home = try await withTimeout { try await conn.call("home.get") }
            let out = try JSONEncoder.sorted.encode(home)
            FileHandle.standardOutput.write(out + Data("\n".utf8))
            return home["api_version"]?.intValue == clientAPIVersion ? 0 : 2
        } catch {
            FileHandle.standardError.write(Data("probe failed: \(error)\n".utf8))
            return 1
        }
    }

    static func printStrings() {
        let info = ["bundle": Bundle.module.bundlePath,
                    "zh-Hans": UIText.t("home.title", "zh-Hans"), "en": UIText.t("home.title", "en")]
        if let data = try? JSONEncoder.sorted.encode(info) {
            FileHandle.standardOutput.write(data + Data("\n".utf8))
        }
    }

    private struct Timeout: Error {}

    private static func withTimeout(_ body: @escaping @Sendable () async throws -> JSONValue) async throws -> JSONValue {
        try await withThrowingTaskGroup(of: JSONValue.self) { group in
            group.addTask { try await body() }
            group.addTask { try await Task.sleep(nanoseconds: timeoutNs); throw Timeout() }
            defer { group.cancelAll() }
            return try await group.next()!
        }
    }
}

extension JSONEncoder {
    static var sorted: JSONEncoder {
        let e = JSONEncoder()
        e.outputFormatting = [.sortedKeys, .withoutEscapingSlashes]
        return e
    }
}
