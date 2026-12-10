// client/Tests/MEgentCoreTests/Stage5ModelTests.swift
import Foundation
import Testing
@testable import MEgentCore

private func json(_ text: String) throws -> JSONValue {
    try JSONDecoder().decode(JSONValue.self, from: Data(text.utf8))
}

@Test func apiVersionIsEight() {
    #expect(clientAPIVersion == 14)
}

@Test func connectorItemV8Parses() throws {
    let item = try #require(ConnectorItemV8(try json("""
        {"id":"k_00000001","title":"Notion","name":"com.notion/mcp","source":"remote","package":"","version":"",
         "drawer":"work","status":"installed","secrets":[],"kind":"remote","added_by":"agent","task_id":"t_1",
         "origin":"registry","url":"https://mcp.notion.com/mcp","auth":"oauth","enabled":true,"state":"awaiting_login",
         "running":false,"last_called_at":null,"last_error":null,"paste_view":null,"headers":[],"unofficial":false,
         "functions":[{"name":"search","description":"d","suggested_tier":1,"tier":null,"floor":1,"enabled":true,"payment":false}]}
        """)))
    #expect(item.state == "awaiting_login" && item.addedBy == "agent" && item.functions.first?.enabled == true)
}

@Test func pastedItemHidesSecretAndCarriesRefusal() throws {
    let item = try #require(PastedItemView(try json("""
        {"name":"d","kind":"command","argv":["/usr/bin/docker"],
         "secrets":[{"ref":"ARG_1","where":"arg","label":"第 1 个参数","masked":"••••"}],
         "refused":{"key":"connector.container_refused","params":{}},"warnings":["connector.unofficial_warning"]}
        """)))
    #expect(item.refused?.key == "connector.container_refused" && item.secrets.first?.masked == "••••")
}

@Test func skillDraftViewParses() throws {
    let d = try #require(SkillDraftView(try json("""
        {"id":"d_1","status":"ready","name":"quarterly-deck","from_others":0,"files":{"SKILL.md":"---"},"scripts":[],
         "replacements":[{"file":"SKILL.md","original":"王建国","placeholder":"[某同事]","kind":"person"}],
         "flagged":[{"file":"SKILL.md","text":"那件事","why":"具体事件"}],"removed":[],"error":null,"expires_at":"2026-12-22"}
        """)))
    #expect(d.replacements.first?.placeholder == "[某同事]" && d.flagged.count == 1)
}

@Test func importReportCarriesScriptsNote() throws {
    let r = try #require(SkillImportReport(try json("""
        {"id":"i_1","status":"ready","url":null,"scripts_note":"带脚本：Python。","packs":[{"index":0,"name":"ppt-maker",
         "description":"d","files":["SKILL.md"],"has_scripts":true,"script_langs":["Python"],"intro":"i","suspicious":[],
         "needs":[{"what":"python-pptx","missing":true}],"clash":false}]}
        """)))
    #expect(r.packs.first?.needs.first?.missing == true && r.scriptsNote != nil)
}

@Test func stage5WrappersPreservePicksAndClashMode() async throws {
    let store = ClientStore(call: { method, params in
        #expect(method == "skills.import_confirm")
        #expect(params["drawer"] == .string("work") && params["on_clash"] == .string("keep_both"))
        #expect(params["picks"] == .array([.int(0), .int(2)]))
        return .object(["ids": .array([.string("s_a"), .string("s_b")])])
    })
    let ids = try await store.importConfirm(id: "i_a", drawer: "work", picks: [0, 2], onClash: "keep_both")
    #expect(ids == ["s_a", "s_b"])
}

@Test func draftReviewPreservesExactFilePaths() throws {
    let detail = try #require(SkillDraftView(try json("""
    {"id":"d1","name":"draft","status":"ready","from_others":0,"files":{"scripts/build_report.py":"print(1)"},
     "scripts":["scripts/build_report.py"],"replacements":[],"removed":[],"flagged":[]}
    """)))
    #expect(detail.files["scripts/build_report.py"] == "print(1)")
}

@Test func incompleteSkillRecordIsRejected() {
    #expect(SkillItem(.object(["id": .string("s_bad")])) == nil)
}

@Test func connectorAddedByUserHasText() throws {
    for lang in ["en", "zh-Hans"] {
        let url = URL(fileURLWithPath: #filePath).deletingLastPathComponent()
            .appendingPathComponent("../../Sources/MEgentClient/Resources/\(lang).lproj/Localizable.strings")
        let text = try String(contentsOf: url, encoding: .utf8)
        #expect(text.contains("\"connector.by.user\""))
        #expect(!text.contains("J" + "C"))
    }
}
