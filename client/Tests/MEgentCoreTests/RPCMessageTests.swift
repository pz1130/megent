// client/Tests/MEgentCoreTests/RPCMessageTests.swift
import Testing
import Foundation
@testable import MEgentCore

@Test func decodesResult() throws {
    guard case let .response(id, result, error) = try RPCMessage.decode(Data(#"{"jsonrpc":"2.0","id":3,"result":{"x":1}}"#.utf8)) else { Issue.record("not a response"); return }
    #expect(id == 3 && error == nil && result == .object(["x": .int(1)]))
}

@Test func decodesError() throws {
    guard case let .response(_, _, error) = try RPCMessage.decode(Data(#"{"jsonrpc":"2.0","id":4,"error":{"code":-32003,"message":"no"}}"#.utf8)) else { Issue.record("not a response"); return }
    #expect(error?.code == -32003)
}

@Test func decodesNotification() throws {
    guard case let .notification(n) = try RPCMessage.decode(Data(#"{"jsonrpc":"2.0","method":"home.changed","params":{}}"#.utf8)) else { Issue.record("not a notification"); return }
    #expect(n.method == "home.changed" && n.params.isEmpty)
}

@Test func jsonValueKeepsBoolIntDoubleAndChinese() throws {
    let raw = Data(#"{"ok":true,"n":2,"x":1.5,"s":"中文","a":[null,false]}"#.utf8)
    let v = try JSONDecoder().decode(JSONValue.self, from: raw)
    #expect(v["ok"] == .bool(true) && v["n"] == .int(2) && v["x"] == .double(1.5) && v["s"] == .string("中文"))
    #expect(v["a"] == .array([.null, .bool(false)]))
    #expect(try JSONDecoder().decode(JSONValue.self, from: JSONEncoder().encode(v)) == v)
}

// 下面两个测试主要是让编译器检查：通知和调用结果能从 actor 传到界面所在的 MainActor
@Test func notificationsCrossFromActorToMainActor() async throws {
    let conn = ControlConnection()
    try await conn.handle(line: Data(#"{"jsonrpc":"2.0","method":"card.updated","params":{"card_id":"c_1","status":"answered"}}"#.utf8))
    let got = await Task { @MainActor in
        var it = conn.notifications.makeAsyncIterator()
        return await it.next()
    }.value
    #expect(got?.method == "card.updated" && got?.params["status"] == .string("answered"))
}

@Test func callResultCrossesActorBoundary() async throws {
    let sent = SentLines()
    let conn = ControlConnection(sendOverride: { await sent.add($0) })
    async let r = conn.call("home.get", ["limit": .int(10)])
    try await Task.sleep(nanoseconds: 50_000_000)
    try await conn.handle(line: Data(#"{"jsonrpc":"2.0","id":1,"result":{"health":{"ok":true}}}"#.utf8))
    let v = try await r
    #expect(v["health"]?["ok"] == .bool(true))
    let line = try #require(await sent.lines.first)
    #expect(try JSONDecoder().decode(JSONValue.self, from: line)["params"] == .object(["limit": .int(10)]))
}

actor SentLines { var lines: [Data] = []; func add(_ d: Data) { lines.append(d) } }

@Test func overlongSocketPathFailsInsteadOfCrashing() async throws {
    // macOS 的 sun_path 只有 104 字节；NWConnection 拿到更长的路径会直接崩掉整个进程
    let conn = ControlConnection(socketPath: "/tmp/" + String(repeating: "x", count: 120) + "/client.sock")
    await #expect(throws: ConnectionError.self) { try await conn.connect() }
}

final class TestOnce: @unchecked Sendable {
    private let lock = NSLock(); private var done = false
    func run(_ body: () -> Void) { lock.lock(); defer { lock.unlock() }; if !done { done = true; body() } }
}

/// 等 body 最多 seconds 秒；到点还没完就返回 nil，不等 body（测试用，免得一个卡住的调用把整个测试挂住）
func within<T: Sendable>(_ seconds: Double, _ body: @escaping @Sendable () async -> T) async -> T? {
    await withCheckedContinuation { (cont: CheckedContinuation<T?, Never>) in
        let once = TestOnce()
        Task { let v = await body(); once.run { cont.resume(returning: v) } }
        Task { try? await Task.sleep(nanoseconds: UInt64(seconds * 1e9)); once.run { cont.resume(returning: nil) } }
    }
}

@Test func cancellingAWaitingCallEndsIt() async throws {
    // 审阅：服务端收下请求却一直不回，--probe 的超时要能把调用停下
    let conn = ControlConnection(sendOverride: { _ in })
    let t = Task { try await conn.call("home.get") }
    try await Task.sleep(nanoseconds: 50_000_000)
    t.cancel()
    let ended = await within(2) { (try? await t.value) == nil }
    #expect(ended == true)
}
