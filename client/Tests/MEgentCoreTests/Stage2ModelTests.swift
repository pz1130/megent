// client/Tests/MEgentCoreTests/Stage2ModelTests.swift
import Foundation
import Testing
@testable import MEgentCore

private func json(_ text: String) throws -> JSONValue {
    try JSONDecoder().decode(JSONValue.self, from: Data(text.utf8))
}

@Test func apiVersionIsSixOrLater() {
    #expect(clientAPIVersion >= 6)
}

@Test func homeV3ParsesAndCountMustMatch() throws {
    let good = try json("""
        {"api_version":14,"needs_you":[{"kind":"task","task_id":"t_1","waiting":"暂停中，等你发\\"继续\\"：审计邮件"}],
         "needs_you_count":1,"health":{"ok":true,"problems":[]},"recent":[],
         "tasks":[{"task_id":"t_1","title":"审计邮件","state_text":"已暂停","waiting":"暂停中","drawer":"work","origin":"user"}],
         "budget":{"spent":"12.30 CNY","limit":"300.00 CNY","estimated":false},
         "copyme":{"active":false},"import":null}
        """)
    let home = try #require(HomeV3(good))
    #expect(home.needsYouCount == 1 && home.needsYou.first?.taskId == "t_1")
    #expect(home.tasks.first?.waiting == "暂停中" && home.budget?.limit == "300.00 CNY")
    let bad = try json("""
        {"api_version":14,"needs_you":[],"needs_you_count":2,"health":{"ok":true,"problems":[]},"recent":[],
         "tasks":[],"budget":null,"copyme":{"active":false},"import":null}
        """)
    #expect(HomeV3(bad) == nil)
}

@Test func taskDetailParses() throws {
    let d = try #require(TaskDetail(try json("""
        {"task_id":"t_1","title":"转 PDF","state":"done","state_text":"做完了","drawer":"work","origin":"user",
         "words":["把表格转成 PDF"],"plan":{"version":2,"steps":[{"text":"转换","done":true}]},
         "steps":[{"id":3,"tool":"Bash","outcome":"ok","at":"2026-11-14T08:00:00Z"}],"messages":[],
         "delivery":{"verified":[],"unverified":[{"text":"初稿","why":null}],"not_done":[],"files":["a.pdf"]},
         "installs":[{"source":"pypi","spec":"tabulate","reason":"转表格"}],"can_undo":true}
        """)))
    #expect(d.plan?.steps.first?.done == true && d.steps.first?.tool == "Bash" && d.canUndo)
}

@Test func taskDetailMode() throws {
    let base = """
        {"task_id":"t_1","title":"天气","state":"done","state_text":"做完了","drawer":"personal","origin":"user",
         "words":["明天天气"],"plan":null,"steps":[],"messages":[],"delivery":null,"installs":[],"can_undo":false%@}
        """
    let fast = try #require(TaskDetail(try json(String(format: base, ",\"mode\":\"fast\",\"thinking\":\"off\",\"effort\":\"low\",\"memory_search\":\"off\""))))
    let old = try #require(TaskDetail(try json(String(format: base, ""))))
    #expect(fast.mode == "fast" && fast.thinking == "off" && fast.effort == "low" && fast.memorySearch == "off")
    #expect(old.mode == "normal" && old.thinking == "on" && old.effort == "medium" && old.memorySearch == "auto")
}

@Test func workThinkingCapsParsesStates() throws {
    let none = WorkThinkingCaps(settings: try json("{}"))
    #expect(!none.checking && none.canDisable && none.canSetEffort)

    let checking = WorkThinkingCaps(settings: try json(#"{"models.work_thinking_caps":{"checking":true}}"#))
    #expect(checking.checking && checking.canDisable && checking.canSetEffort)

    let minimax = WorkThinkingCaps(settings: try json(#"{"models.work_thinking_caps":{"off":false,"effort":true,"on_shape":"adaptive"}}"#))
    #expect(!minimax.checking && !minimax.canDisable && minimax.canSetEffort)

    let zhipu = WorkThinkingCaps(settings: try json(#"{"models.work_thinking_caps":{"off":true,"effort":false,"on_shape":"extra_body_enabled"}}"#))
    #expect(!zhipu.checking && zhipu.canDisable && !zhipu.canSetEffort)
}

@Test func composerChoicesDeriveModelAndLevels() throws {
    let base = #""models.providers":[{"id":"mmx","models":["MiniMax-M3.1-Flash","MiniMax-M3.1","MiniMax-M3.1"]},{"id":"ds"}],"models.slots":{"work":{"provider":"mmx","model":"MiniMax-M3.1-Flash"},"background":null,"screen":null}"#
    let plain = ComposerChoices(settings: try json("{" + base + "}"))
    #expect(plain.picked == nil && plain.nextModel?.model == "MiniMax-M3.1-Flash")
    #expect(plain.providers.count == 1 && plain.providers[0].models.map(\.model) == ["MiniMax-M3.1-Flash", "MiniMax-M3.1"])
    #expect(plain.thinkingLevel == "medium" && plain.levels == ["off", "low", "medium", "high"] && plain.memory == "auto")

    let minimaxOff = ComposerChoices(settings: try json("{" + base + #","tasks.thinking":"off","tasks.effort":"high","tasks.memory_search":"off","tasks.model":{"provider":"mmx","model":"MiniMax-M3.1"},"models.work_thinking_caps":{"off":false,"effort":true}}"#))
    #expect(minimaxOff.forcedOn && minimaxOff.thinkingLevel == "high" && minimaxOff.memory == "off")
    #expect(minimaxOff.nextModel?.model == "MiniMax-M3.1")

    let noEffort = ComposerChoices(settings: try json("{" + base + #","tasks.model":{"provider":"gone","model":"x"},"models.work_thinking_caps":{"off":true,"effort":false}}"#))
    #expect(noEffort.picked == nil && noEffort.levels == ["off", "on"] && noEffort.thinkingLevel == "on")
}

@Test func convRowsParseAndSidebarGroups() throws {
    let rows = try ["""
        {"id":"t:t_1","kind":"task","title":"审计邮件","state_text":"已暂停","waiting":"暂停中","drawer":"work",
         "last_at":"2026-11-14T08:00:00Z","ended":false,"task_ids":["t_1","t_4"],"latest_task":"t_4"}
        ""","""
        {"id":"t:t_2","kind":"task","title":"周报","state_text":"在做","waiting":null,"drawer":"work",
         "last_at":"2026-11-14T07:00:00Z","ended":false,"task_ids":["t_2"],"latest_task":"t_2"}
        ""","""
        {"id":"s:sc_1","kind":"schedule","title":"发周报给王总","state_text":null,"waiting":null,"drawer":"work",
         "last_at":null,"ended":true,"task_ids":[],"latest_task":null}
        ""","""
        {"id":"general","kind":"general","title":null,"state_text":null,"waiting":null,"drawer":null,
         "last_at":null,"ended":false,"task_ids":[],"latest_task":null}
        """].map { try #require(ConvRow(try json($0))) }
    #expect(rows[0].latestTask == "t_4" && rows[2].latestTask == nil)
    let groups = sidebarSections(rows)
    #expect(groups.map(\.0) == [.needsYou, .active, .ended, .general])
    #expect(groups.map { $0.1.map(\.id) } == [["t:t_1"], ["t:t_2"], ["s:sc_1"], ["general"]])
    #expect(sidebarSections([rows[3]]).map(\.0) == [.general])          // 空的组不出现
}

@Test func routedChatItemParses() throws {
    let item = try #require(ChatItem(try json("""
        {"id":"route:7","kind":"routed","conversation":"general","task_id":"t_1","title":"审计邮件","new":false,
         "created_at":"2026-11-14T08:00:00Z"}
        """)))
    #expect(item.conversation == "general" && item.routedTitle == "审计邮件" && item.routedNew == false)
}

@Test func routedPushIsInsertedOnce() async throws {
    let store = ClientStore(call: { _, _ in .null })
    let item = try json("""
        {"id":"route:7","kind":"routed","conversation":"general","task_id":"t_1","title":"审计邮件","new":false,
         "created_at":"2026-11-14T08:00:00Z"}
        """)
    let n = RPCNotification(method: "chat.appended", params: ["item": item])
    await store.receive(n)
    await store.receive(n)                                            // 同一条推两次（重连补推）
    #expect(await store.timeline.count == 1)
    #expect(await store.timeline.first?["id"]?.stringValue == "route:7")
}

@Test func stringIdItemsKeepTheirIdsAndKeys() throws {
    let inbox = try #require(ChatItem(try json("""
        {"who":"you","id":"inbox:3","text":"补一句","files":[],"created_at":"2026-11-14T08:00:00Z","conversation":"t:t_1"}
        """)))
    #expect(inbox.id == "inbox:3" && inbox.who == "you" && inbox.routedTitle == nil)
    let old = try #require(ChatItem(try json("""
        {"who":"it","id":12,"text":"好","files":[],"created_at":"2026-11-14T08:00:00Z"}
        """)))
    #expect(old.id == "it:12" && old.conversation == "")
    #expect(ClientStore.key(try json(#"{"who":"you","id":"inbox:3"}"#)) == "inbox:3")
    #expect(ClientStore.key(try json(#"{"id":"route:7","kind":"routed"}"#)) == "route:7")
    #expect(ClientStore.key(try json(#"{"who":"it","id":12}"#)) == "it:12")
}

@Test func noteAndScheduleRowsParse() throws {
    let n = try #require(NoteRow(try json("""
        {"id":"n_000000000001","drawer":"personal","topic":"购物网站","content":"发票在我的订单里","status":"active",
         "basis":[3],"last_used_at":null}
        """)))
    #expect(n.topic == "购物网站" && n.lastUsedAt == nil)
    #expect(n.author == "agent" && !n.byUser && n.version == 0)
    let mine = try #require(NoteRow(try json("""
        {"id":"n_000000000002","drawer":"work","topic":"周报","content":"模板在共享盘","status":"active",
         "basis":[],"last_used_at":null,"author":"user","version":3}
        """)))
    #expect(mine.byUser && mine.version == 3)
    let s = try #require(ScheduleRow(try json("""
        {"id":"sc_1","text":"每周一早上 8 点……","when":"每周一 08:00","drawer":"work","kind":"task",
         "status":"active","next_due_at":1763251200,"est":"1.00 CNY（估算）"}
        """)))
    #expect(s.when == "每周一 08:00" && s.status == "active")
}

@Test func connectFetchesConversationsSoSidebarIsNotEmpty() async throws {
    let store = ClientStore(call: { m, _ in
        switch m {
        case "home.get": return testHome()
        case "chat.list": return .array([])
        case "conv.list": return try json("""
            {"conversations":[{"id":"t:t_1","kind":"task","title":"审计邮件","state_text":"已暂停","waiting":"暂停中",
              "drawer":"work","last_at":null,"ended":false,"task_ids":["t_1"],"latest_task":"t_1","latest_run":null},
             {"id":"general","kind":"general","title":null,"state_text":null,"waiting":null,"drawer":null,
              "last_at":null,"ended":false,"task_ids":[],"latest_task":null,"latest_run":null}]}
            """)
        default: return .object([:])
        }
    })
    try await store.connected()
    let rows = await store.convRows
    #expect(rows.map(\.id) == ["t:t_1", "general"])
    #expect(sidebarSections(rows).first?.0 == .needsYou)            // 默认选中"要你处理"的第一个
}

@Test func invalidHomeIsRetriedAndNeverInstalled() async throws {
    let count = Counter()
    let store = ClientStore(call: { method, _ in
        switch method {
        case "home.get":
            switch await count.next(method) {
            case 1: return testHome(["needs_you_count": .int(1)])
            case 3: return testHome(["needs_you_count": .int(2)])
            case 4: return .null
            default: return testHome()
            }
        case "chat.list": return .array([])
        default: return .object([:])
        }
    })

    try await store.connected()
    #expect(await store.home == testHome())
    #expect(await store.homeInvalid == false)
    await store.reloadHome()
    #expect(await store.home == testHome())
    #expect(await store.homeInvalid == true)
    await store.reloadHome()
    #expect(await store.homeInvalid == false)
}

@Test func olderServiceStillShowsVersionMismatchWithoutConversationRPC() async throws {
    let log = CallLog()
    let store = ClientStore(call: { method, _ in
        await log.add(method)
        if method == "home.get" { return .object(["api_version": .int(2)]) }
        if method == "conv.list" { throw Boom() }
        return .null
    })
    try await store.connected()
    #expect(await store.home["api_version"]?.intValue == 2)
    #expect(await store.convRows.isEmpty)
    #expect(await log.methods == ["home.get", "chat.list", "settings.get"])
}

@Test func quarantineStillLoadsAPIThreeHomeAndSettings() async throws {
    let quarantine = testHome([
        "health": .object(["ok": .bool(false), "problems": .array([
            .object(["text_key": .string("health.quarantine"), "text": .string("Paused for recovery")]),
        ])]),
    ])
    let store = ClientStore(call: { method, _ in
        switch method {
        case "home.get": return quarantine
        case "settings.get": return .object(["ui.language": .string("en")])
        default: throw RPCError(code: -32602, message: "quarantine")
        }
    })
    try await store.connected()
    #expect(await store.convRows.isEmpty)
    #expect(await store.timeline.isEmpty)
    #expect(await store.settings["ui.language"] == .string("en"))
    #expect(await store.homeInvalid == false)
}

@Test func scopedConversationRequestsPreservePaginationAndRetryIdentifier() async throws {
    let attachment = URL(fileURLWithPath: "/path/file.txt")
    let store = ClientStore(call: { method, params in
        switch method {
        case "chat.list":
            #expect(params["conversation"] == .string("t:t_1"))
            #expect(params["before_id"] == .string("inbox:7"))
            #expect(params["limit"] == .int(Int64(ClientStore.chatPageSize)))
            return try json("""
            [{"id":"inbox:6","who":"you","text":"Oldest","files":[],"created_at":"yesterday","conversation":"t:t_1"}]
            """)
        case "chat.send":
            #expect(params["client_msg_id"] == .string("stable-id"))
            #expect(params["files"] == .array([.string(attachment.path)]))
            #expect(params["task_id"] == .string("t_1"))
            #expect(params["reply_to"] == .int(9))
            #expect(params["new_conversation"] == .bool(false))
            return .object(["task_id": .string("t_1"), "conversation": .string("t:t_1")])
        case "schedules.list":
            #expect(params["schedule_id"] == .string("sc_1"))
            return .object(["schedules": .array([])])
        default:
            Issue.record("Unexpected \(method)")
            return .null
        }
    })
    #expect(await store.chatList(conversation: "t:t_1", beforeId: "inbox:7").map(\.id) == ["inbox:6"])
    let sent = try await store.send(text: "Look", files: [attachment], taskId: "t_1", replyTo: 9, clientMessageId: "stable-id")
    #expect(sent.taskId == "t_1" && sent.conversation == "t:t_1")
    #expect(await store.schedules(scheduleId: "sc_1").isEmpty)
}

@Test func chatPageDistinguishesFailureFromAnEmptyConversation() async throws {
    let counter = Counter()
    let store = ClientStore(call: { method, _ in
        switch await counter.next(method) {
        case 1: throw Boom()
        case 2: return .array([.object(["id": .string("unfinished")])])
        default: return .array([])
        }
    })
    await #expect(throws: Boom.self) { try await store.chatPage(conversation: "t:t_1") }
    await #expect(throws: ClientStoreError.invalidChatPage) { try await store.chatPage(conversation: "t:t_1") }
    #expect(try await store.chatPage(conversation: "t:t_1").isEmpty)
}
