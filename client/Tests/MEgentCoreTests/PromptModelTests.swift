// client/Tests/MEgentCoreTests/PromptModelTests.swift
import Foundation
import Testing
@testable import MEgentCore

private func json(_ text: String) throws -> JSONValue {
    try JSONDecoder().decode(JSONValue.self, from: Data(text.utf8))
}

@Test func promptListParses() throws {
    let list = try #require(PromptList(try json("""
        {"groups":[{"id":"bg","title":"后台提示","sections":[{"id":"bg","title":"后台提示",
          "items":[{"item_id":"bg.route","title":"分流","edited":true,"default_updated":false,"notice":false}]}]}],
         "task":{"current":"stage2-1","latest":"stage2-1.u1","state":"testing",
                 "state_text":"新版本 stage2-1.u1 正在考试","note_text":null,"used_sets":[{"version":"stage2-1"}]}}
        """)))
    #expect(list.groups.first?.sections.first?.items.first?.edited == true)
    #expect(list.task.latest == "stage2-1.u1" && list.task.usedSets == ["stage2-1"] && list.task.noteText == nil)
}

@Test func promptDetailParsesAndRejectsMissingParts() throws {
    let good = try json("""
        {"item_id":"bg.route","kind":"bg","style":"dollar","title":"分流","desc":"判断……",
         "parts":[{"name":"system","text":"你在帮 Alex","placeholders":[]},{"name":"user","text":"$tasks $text","placeholders":["tasks","text"]}],
         "version":"route-1.u1","editing_version":"route-1.u1","active_version":"route-1.u1","default_version":"route-1",
         "default_updated":false,"notice_text":null,"save_warning":null,
         "history":[{"version":"route-1.u1","created_at":"2026-11-20T08:00:00.000Z","is_default":false,"active":true},
                    {"version":"route-1","created_at":null,"is_default":true,"active":false}]}
        """)
    let d = try #require(PromptDetail(good))
    #expect(d.parts.map(\.name) == ["system", "user"] && d.parts[1].placeholders == ["tasks", "text"])
    #expect(d.history.last?.isDefault == true && d.history.first?.active == true)
    let bad = try json(#"{"item_id":"bg.route","kind":"bg"}"#)
    #expect(PromptDetail(bad) == nil)
}

@Test func saveResultMapping() async throws {
    let replies: [JSONValue] = [
        try json(#"{"ok":true,"version":"route-1.u2"}"#),
        try json(#"{"ok":false,"reason_key":"prompts.conflict"}"#),
        try json(#"{"ok":false,"errors":[{"part":"user","missing":["tasks"],"extra":[],"syntax":false,"empty":false,"too_long":false}]}"#),
    ]
    let box = Box(replies)
    let store = ClientStore(call: { _, _ in await box.next() })
    #expect(await store.savePrompt("bg.route", parts: [:], baseVersion: "route-1.u1") == .saved(version: "route-1.u2"))
    #expect(await store.savePrompt("bg.route", parts: [:], baseVersion: "route-1.u1") == .conflict)
    guard case .invalid(let errs) = await store.savePrompt("bg.route", parts: [:], baseVersion: "x") else {
        Issue.record("expected invalid"); return
    }
    #expect(errs.first?.missing == ["tasks"])
}

private actor Box {
    var items: [JSONValue]
    init(_ items: [JSONValue]) { self.items = items }
    func next() -> JSONValue { items.removeFirst() }
}
