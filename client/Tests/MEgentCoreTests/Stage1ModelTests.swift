import Foundation
import Testing
@testable import MEgentCore

private func json(_ text: String) throws -> JSONValue {
    try JSONDecoder().decode(JSONValue.self, from: Data(text.utf8))
}

@Test func stage1APIVersionIsTwo() {
    #expect(clientAPIVersion >= 2)
}

@Test func importStatusParses() throws {
    let result = try json(#"{"run_id":"im_1","state":"trial","text":"正在试读"}"#)
    #expect(ImportStatus(result) == ImportStatus(runId: "im_1", state: "trial", text: "正在试读"))
    #expect(ImportStatus(try json(#"{"run_id":"im_1"}"#)) == nil)
}

/// Only these keep the logo "working" and the client polling: the other open states wait for you, maybe for days.
@Test func importStatusIsActiveOnlyWhileTheServiceWorks() {
    for state in ["parsing", "trial", "full", "drafting"] {
        #expect(ImportStatus(runId: "im_1", state: state, text: "").isActive, "\(state)")
    }
    for state in ["inventoried", "trial_done", "paused_cost", "summary", "reviewing"] {
        #expect(!ImportStatus(runId: "im_1", state: state, text: "").isActive, "\(state)")
    }
}

@Test func inventoryParses() throws {
    let result = try json("""
        {"run_id":"im_1","total_estimate":"9.00 USD","excluded":{"keys":1},"sources":[
          {"no":1,"name":"Acme工作","kind":"folder","part":"文档类文件","blocks":["说话的样子"],
           "file_count":3,"bytes":30,"estimate":"1.00 USD","default_selected":true,
           "unselected_reason":null,"default_drawer":"work"},
          {"no":2,"name":"财务","kind":"folder","part":"文档类文件","blocks":[],
           "file_count":2,"bytes":20,"estimate":"2.00 USD","default_selected":false,
           "unselected_reason":"财务资料","default_drawer":"personal"}
        ]}
        """)
    let inventory = try #require(Inventory(result))
    #expect(inventory.runId == "im_1")
    #expect(inventory.totalEstimate == "9.00 USD")
    #expect(inventory.sources.map(\.id) == [1, 2])
    #expect(inventory.sources.map(\.defaultDrawer) == ["work", "personal"])
    #expect(inventory.sources.filter(\.defaultSelected).map(\.id) == [1])
    #expect(inventory.sources.first?.unselectedReason == nil)
    #expect(inventory.sources.last?.unselectedReason == "财务资料")
}

@Test func homeTracksCopyMeAndImportAcrossReloads() async throws {
    let activeHome = try json("""
        {"api_version":2,"needs_you":[],"health":{"ok":true,"problems":[]},"recent":[],
         "copyme":{"active":true},"import":{"run_id":"im_1","state":"full","text":"正在读全部材料（3/10）"}}
        """)
    let visits = Counter()
    let store = ClientStore(call: { method, _ in
        guard method == "home.get" else { return .null }
        if await visits.next(method) == 1 { return activeHome }
        return .object(["api_version": .int(2), "copyme": .object(["active": .bool(false)]), "import": .null])
    })
    try await store.connected()
    #expect(await store.copyMeActive)
    #expect(await store.importStatus?.text == "正在读全部材料（3/10）")
    await store.reloadHome()
    #expect(await store.copyMeActive == false)
    #expect(await store.importStatus == nil)
}

@Test func importBusyErrorCarriesRunId() throws {
    let message = Data("""
        {"jsonrpc":"2.0","id":8,"error":{"code":-32602,"message":"import busy",
         "data":{"run_id":"im_1","state":"parsing"}}}
        """.utf8)
    guard case let .response(_, _, error?) = try RPCMessage.decode(message) else {
        Issue.record("Expected an import busy response")
        return
    }
    #expect(error.data?["run_id"] == .string("im_1"))
    #expect(error.data?["state"] == .string("parsing"))
}

@Test func onlyOutgoingFilesCanBeOpened() throws {
    let outgoing = try json("""
        {"who":"it","kind":"file","id":42,"text":"档案.docx","files":["档案.docx"],"created_at":"now"}
        """)
    let incoming = try json("""
        {"who":"you","kind":"user","id":42,"text":"","files":["档案.docx"],"created_at":"now"}
        """)
    #expect(TimelineItem(outgoing)?.outgoingFileId == 42)
    #expect(TimelineItem(incoming)?.outgoingFileId == nil)
}

@Test func quarantinedServiceStillLoadsHomeAndSettings() async throws {
    let store = ClientStore(call: { method, _ in
        switch method {
        case "home.get": return .object(["api_version": .int(2)])
        case "chat.list": throw RPCError(code: -32602, message: "quarantine")
        case "settings.get": return .object(["ui.language": .string("en")])
        default: return .null
        }
    })
    try await store.connected()
    #expect(await store.home["api_version"] == .int(2))
    #expect(await store.settings["ui.language"] == .string("en"))
    #expect(await store.timeline.isEmpty)
}

@Test func timelineIdentifiesBindingPromptsByMessageType() throws {
    let binding = try json("""
        {"who":"it","id":3,"kind":"text","text":"Localized prompt","files":[],"created_at":"now",
         "body":{"text_key":"binding.started"}}
        """)
    let message = try json("""
        {"who":"you","id":3,"kind":"user","text":"Localized prompt","files":[],"created_at":"now"}
        """)
    #expect(TimelineItem(binding)?.isBindingPrompt == true)
    #expect(TimelineItem(message)?.isBindingPrompt == false)
}

@Test func taskMessagesAndNewCardsRefreshHome() async throws {
    let counter = Counter()
    let store = ClientStore(call: { method, _ in
        guard method == "home.get" else { return .array([]) }
        return testHome(["version": .int(Int64(await counter.next(method)))])
    })
    try await store.connected()
    await store.receive(RPCNotification(method: "chat.appended", params: [
        "item": .object(["who": .string("you"), "id": .int(1), "task_id": .string("t_1")]),
    ]))
    #expect(await store.home["version"] == .int(2))
    await store.receive(RPCNotification(method: "chat.appended", params: [
        "item": .object(["who": .string("it"), "id": .int(1), "card": .object(["status": .string("open")])]),
    ]))
    #expect(await store.home["version"] == .int(3))
}

@Test func homeImportPromptFollowsServerFlag() async throws {
    let visits = Counter()
    let store = ClientStore(call: { method, _ in
        guard method == "home.get" else { return .null }
        let first = await visits.next(method) == 1
        return .object(["api_version": .int(2), "needs_you": .array([]), "recent": .array([]),
                        "health": .object(["ok": .bool(true), "problems": .array([])]),
                        "copyme": .object(["active": .bool(false)]), "import": .null,
                        "import_prompt": .bool(first)])
    })
    try await store.connected()
    #expect(await store.importPrompt)
    await store.reloadHome()
    #expect(await store.importPrompt == false)       // 忽略或做完之后服务端给 false
}

@Test func homeImportPromptMissingMeansNoPrompt() async throws {
    let store = ClientStore(call: { method, _ in
        method == "home.get" ? .object(["api_version": .int(9), "needs_you": .array([]), "recent": .array([]),
                                        "health": .object(["ok": .bool(true), "problems": .array([])]),
                                        "copyme": .object(["active": .bool(false)]), "import": .null]) : .null
    })
    try await store.connected()
    #expect(await store.importPrompt == false)        // 旧服务端没有这个字段：不提示
}

@Test func inventoryReadsPickedFolders() throws {
    let raw = try json("""
    {"run_id":"im_1","sources":[],"total_estimate":"0","python":"/usr/bin/python3",
     "folders":[{"path":"/Users/me/Documents/资料","problem":null,"file_count":12},
                {"path":"/Users/me/Desktop/x","problem":"denied","file_count":0}]}
    """)
    let inv = try #require(Inventory(raw))
    #expect(inv.folders.map(\.path) == ["/Users/me/Documents/资料", "/Users/me/Desktop/x"])
    #expect(inv.folders.map(\.problem) == [nil, "denied"])
    #expect(inv.folders.first?.fileCount == 12)
    #expect(inv.python == "/usr/bin/python3")
    let old = try #require(Inventory(try json(#"{"run_id":"im_1","sources":[],"total_estimate":"0"}"#)))
    #expect(old.folders.isEmpty && old.python == nil)
}

@Test func healthKeepsProblemKindsAndSplitsHeadlines() throws {
    let health = try #require(Health(try json(#"""
    {"ok":false,"problems":[
      {"text_key":"health.model_unreachable","params":{"host":"apihgfk.zhaisir.com"},
       "text":"连不上模型服务 apihgfk.zhaisir.com。检查网络或代理，或在“设置 → 模型”里换一个。"},
      {"text_key":"health.model_unreachable","params":{"host":"api.example.com"},
       "text":"Can't reach the model service api.example.com. Check your network or proxy."},
      {"text_key":"health.disk_low","params":{},"text":"磁盘剩余不到 5 GB"}]}
    """#)))
    #expect(health.problems.count == 3)
    #expect(health.items[0].headline.title == "连不上模型服务 apihgfk.zhaisir.com")
    #expect(health.items[0].headline.detail == "检查网络或代理，或在“设置 → 模型”里换一个。")
    #expect(health.items[1].headline.title == "Can't reach the model service api.example.com")
    #expect(health.items[2].headline.title == "磁盘剩余不到 5 GB" && health.items[2].headline.detail.isEmpty)
    #expect(health.items[0].opensModelSettings && !health.items[2].opensModelSettings)
}
