// client/Tests/MEgentCoreTests/ResyncTests.swift
import Testing
import Foundation
@testable import MEgentCore

actor CallLog { var methods: [String] = []; func add(_ m: String) { methods.append(m) } }
actor Counter { var counts: [String: Int] = [:]; func next(_ m: String) -> Int { counts[m, default: 0] += 1; return counts[m]! } }
actor Flag { var on: Bool; init(_ v: Bool) { on = v }; func get() -> Bool { on }; func set(_ v: Bool) { on = v } }
struct Boom: Error {}
actor Gate {
    var waiters: [CheckedContinuation<Void, Never>] = []; var isOpen = false
    func wait() async { if isOpen { return }; await withCheckedContinuation { waiters.append($0) } }
    func open() { isOpen = true; waiters.forEach { $0.resume() }; waiters = [] }
}
func item(_ id: Int64, _ text: String) -> JSONValue { .object(["who": .string("it"), "id": .int(id), "text": .string(text)]) }

func testHome(_ extra: [String: JSONValue] = [:]) -> JSONValue {
    .object([
        "api_version": .int(Int64(clientAPIVersion)), "needs_you": .array([]), "needs_you_count": .int(0),
        "health": .object(["ok": .bool(true), "problems": .array([])]), "recent": .array([]),
        "tasks": .array([]), "budget": .null, "copyme": .object(["active": .bool(false)]), "import": .null,
    ].merging(extra) { _, replacement in replacement })
}

@Test func resyncReadsHomeChatSettingsAndConversationsOnEveryConnect() async throws {
    let log = CallLog()
    let store = ClientStore(call: { m, _ in
        await log.add(m)
        if m == "home.get" { return testHome() }
        return m == "chat.list" ? .array([]) : .object([:])
    })
    try await store.connected()
    try await store.connected()                               // 重连以后再来一遍
    let onePass = ["home.get", "chat.list", "settings.get", "conv.list", "persona.list"]
    #expect(await log.methods == onePass + onePass)
}

@Test func pushDuringResyncIsReplayedNotLost() async throws {
    let gate = Gate()
    let store = ClientStore(call: { m, _ in
        switch m {
        case "home.get": return testHome()
        case "chat.list": return .array([item(1, "旧的")])
        default: await gate.wait(); return .object(["ui.language": .string("zh-Hans")])
        }
    })
    let sync = Task { try await store.connected() }
    try await Task.sleep(nanoseconds: 100_000_000)            // 对话已经读完，正卡在读设置
    await store.receive(RPCNotification(method: "chat.appended", params: ["item": item(2, "新的")]))
    await store.receive(RPCNotification(method: "chat.appended", params: ["item": item(1, "旧的")]))   // 快照里已有，不重复
    await gate.open()
    try await sync.value
    #expect(await store.timeline.compactMap { $0["id"]?.intValue } == [2, 1])
}

@Test func cardUpdateDuringResyncIsAppliedAfterSnapshot() async throws {
    let gate = Gate(); let n = Counter()
    let card: JSONValue = .object(["who": .string("it"), "id": .int(5), "card": .object(["card_id": .string("c_1"), "status": .string("open")])])
    let store = ClientStore(call: { m, _ in
        let k = await n.next(m)
        switch m {
        case "home.get": return testHome(["round": .int(Int64(k))])
        case "chat.list": return .array([card])
        default: await gate.wait(); return .object([:])
        }
    })
    let sync = Task { try await store.connected() }
    try await Task.sleep(nanoseconds: 100_000_000)
    await store.receive(RPCNotification(method: "card.updated", params: ["card_id": .string("c_1"), "status": .string("answered"), "answered_via": .string("feishu")]))
    await gate.open()
    try await sync.value
    #expect(await store.timeline.first?["card"]?["status"] == .string("answered"))   // 没被旧快照盖回 open
    #expect(await store.timeline.first?["card"]?["answered_via"] == .string("feishu"))
    #expect(await store.home["round"] == .int(2))                                     // 装完快照后重读了首页
}

@Test func settingsChangedPushReloadsSettings() async throws {
    let n = Counter()
    let store = ClientStore(call: { m, _ in
        switch m {
        case "home.get": return testHome()
        case "chat.list": return .array([])
        case "settings.get":
            let k = await n.next(m)
            return .object(["secrets_present": .object(k >= 2 ? ["feishu:app_secret": .bool(true)] : [:])])
        default: return .object([:])
        }
    })
    try await store.connected()
    #expect(await store.settings["secrets_present"] == .object([:]))
    await store.receive(RPCNotification(method: "settings.changed", params: [:]))      // 钥匙串晚到的写入完成了
    #expect(await store.settings["secrets_present"] == .object(["feishu:app_secret": .bool(true)]))
    #expect(await store.home == testHome())                                              // 只重读设置
}

@Test func settingsChangedDuringResyncIsAppliedAfterSnapshot() async throws {
    let n = Counter(); let gate = Gate()
    let store = ClientStore(call: { m, _ in
        switch m {
        case "home.get": return testHome()
        case "chat.list": return .array([])
        case "settings.get":
            let k = await n.next(m)
            if k == 1 { await gate.wait(); return .object(["v": .int(1)]) }             // 同步时读到的是旧的
            return .object(["v": .int(2)])
        default: return .object([:])
        }
    })
    let sync = Task { try await store.connected() }
    try await Task.sleep(nanoseconds: 100_000_000)
    await store.receive(RPCNotification(method: "settings.changed", params: [:]))
    await gate.open()
    try await sync.value
    #expect(await store.settings["v"] == .int(2))                                        // 暂存的推送重放后重读了设置
}

@Test func olderConnectionsSnapshotDoesNotOverwriteNewer() async throws {
    let gate = Gate(); let n = Counter()
    let store = ClientStore(call: { m, _ in
        let k = await n.next(m)
        if m == "settings.get" && k == 1 { await gate.wait() }   // 第一次连接的同步卡住
        if m == "home.get" { return testHome(["round": .int(Int64(k))]) }
        return m == "chat.list" ? .array([item(Int64(k), "第\(k)次")]) : .object(["round": .int(Int64(k))])
    })
    let first = Task { try await store.connected() }
    try await Task.sleep(nanoseconds: 100_000_000)
    try await store.connected()                               // 断了又连上：第二次同步先做完
    await gate.open(); try await first.value                  // 旧连接的结果这才回来
    let home = await store.home, settings = await store.settings
    #expect(home["round"] == .int(2) && settings["round"] == .int(2))
    #expect(await store.timeline.compactMap { $0["id"]?.intValue } == [2])
}

@Test func failedResyncStopsBufferingAndCanRetry() async throws {
    let fail = Flag(true)
    let store = ClientStore(call: { m, _ in
        if m == "chat.list", await fail.get() { throw Boom() }   // 同步途中一次请求失败，连接还在
        if m == "home.get" { return testHome() }
        return m == "chat.list" ? .array([]) : .object([:])
    })
    await #expect(throws: Boom.self) { try await store.connected() }
    await store.receive(RPCNotification(method: "chat.appended", params: ["item": item(9, "新的")]))
    #expect(await store.timeline.compactMap { $0["id"]?.intValue } == [9])   // 不再一直暂存，新消息照常显示
    await fail.set(false)
    try await store.connected()                                               // 过一会儿重试，成功
}

@Test func staleHomeReloadDoesNotOverwriteNewerSnapshot() async throws {
    let gate = Gate(); let n = Counter()
    let store = ClientStore(call: { m, _ in
        let k = await n.next(m)
        if m == "home.get" && k == 2 { await gate.wait() }       // 第一次连上后那次首页刷新卡住
        if m == "home.get" { return testHome(["v": .int(Int64(k))]) }
        return m == "chat.list" ? .array([]) : .object(["v": .int(Int64(k))])
    })
    try await store.connected()                                  // 首页第 1 版
    let reload = Task { await store.receive(RPCNotification(method: "home.changed", params: [:])) }   // 第 2 次读首页，卡住
    try await Task.sleep(nanoseconds: 100_000_000)
    try await store.connected()                                  // 重连：首页第 3 版
    await gate.open(); await reload.value                        // 旧的刷新这才回来
    #expect(await store.home["v"] == .int(3))
}

@Test func timelineParsesTheSharedChatItemSamples() throws {
    let url = URL(fileURLWithPath: #filePath).deletingLastPathComponent().appendingPathComponent("Fixtures/chat_items.json")
    let samples = try #require(try JSONDecoder().decode(JSONValue.self, from: Data(contentsOf: url)).arrayValue)
    let items = samples.compactMap(TimelineItem.init)
    #expect(items.count == samples.count)                        // 控制服务推的、chat.list 读的，客户端都认得
    #expect(items.map(\.id) == ["it:7", "it:8", "it:9", "you:3"])
    #expect(items[1].card?.status == "open" && items[1].card?.options.count == 2 && items[3].files == ["合同.pdf"])
}

@Test func connectionEventsFireOnEveryConnect() async throws {
    let conn = ControlConnection(sendOverride: { _ in })
    await conn.didConnect(); await conn.didDisconnect(); await conn.didConnect()
    var it = conn.connectionEvents.makeAsyncIterator()
    #expect(await it.next() == .connected)
    #expect(await it.next() == .disconnected)
    #expect(await it.next() == .connected)
}
