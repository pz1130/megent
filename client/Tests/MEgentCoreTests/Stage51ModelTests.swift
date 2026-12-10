import Foundation
import Testing
@testable import MEgentCore

private func json(_ text: String) throws -> JSONValue {
    try JSONDecoder().decode(JSONValue.self, from: Data(text.utf8))
}

@Test func apiVersionIsNine() {
    #expect(clientAPIVersion == 14)
}

@Test func pluginReportParses() throws {
    let r = try #require(PluginReport(try json("""
        {"id":"i_1","status":"ready","kind":"plugin",
         "plugin":{"name":"commercial-legal","version":"1.0.2","author":"Anthropic","description":"d","intro":"i","readme":null,"source":"file","url":null},
         "skills":[{"key":"command:review","name":"commercial-legal-review","description":"d","from":"command","has_scripts":false,
                    "script_langs":[],"dropped":["allowed-tools: Read"],"clash":false,"deleted_before":true,"off_before":false}],
         "connectors":[{"key":"mcp:Notes","orig_name":"Notes","name":"Notes","title":"Notes","description":"","kind":"command",
                        "remote_auth":null,"remote_why":null,"slots":[{"name":"NOTES_KEY","where":"env","header":null,"default":null,"required_now":false}],
                        "shared_with":null,"plugin_program":true,"replace":null,"deleted_before":false}],
         "removed_on_replace":[],"skipped":[{"part":"hooks/hooks.json","why":"plugin.skip.hooks"}],
         "suspicious":[],"mentions":[{"file":"x","kind":"path","text":"~/.claude/a","note":null}],"scripts_note":null,"clash":null}
        """)))
    #expect(r.skills.first?.deletedBefore == true && r.connectors.first?.slots.first?.name == "NOTES_KEY")
    #expect(r.skipped.first?.why == "plugin.skip.hooks" && r.clash == nil)
}

@Test func pluginConfirmSendsFillsAndKeys() async throws {
    let store = ClientStore(call: { method, params in
        #expect(method == "plugins.confirm")
        #expect(params["skills"] == .array([.string("skill:a")]) && params["connectors"] == .array([.string("mcp:Notes")]))
        #expect(params["fills"] == .object(["NOTES_KEY": .string("v")]) && params["on_clash"] == .string("replace"))
        return .object(["id": .string("p_00000001")])
    })
    let pid = try await store.pluginConfirm(id: "i_00000001", drawer: "work", skills: ["skill:a"],
                                            connectors: ["mcp:Notes"], fills: ["NOTES_KEY": "v"], onClash: "replace")
    #expect(pid == "p_00000001")
}

@Test func pluginDetailParses() throws {
    let d = try #require(PluginDetail(try json("""
        {"plugin":{"id":"p_1","name":"x","version":"1","description":"","author":"","source":"file","url":null,"drawer":"work",
                   "enabled":true,"skipped":[],"failed":[],"deleted_parts":[],"imported_at":"t","updated_at":"t","tree_sha256":"s"},
         "skills":[{"id":"s_1","name":"a","enabled":true,"own_enabled":true}],
         "connectors":[{"id":"k_1","title":"Slack","state":"ready","own_enabled":true,"shared_with":["y"],"yours":false}],
         "next_steps":[{"connector_id":null,"title":"X","state":"failed","why":"装不上"}]}
        """)))
    #expect(d.nextSteps.first?.state == "failed" && d.connectors.first?.sharedWith == ["y"])
}
