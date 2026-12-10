// client/Tests/MEgentCoreTests/Stage3ModelTests.swift
import Foundation
import Testing
@testable import MEgentCore

private func json(_ text: String) throws -> JSONValue {
    try JSONDecoder().decode(JSONValue.self, from: Data(text.utf8))
}

@Test func stage3ApiVersionIsAtLeastSix() {
    #expect(clientAPIVersion >= 6)
}

@Test func cardCarriesFreeTextActionAndExamples() throws {
    let c = try #require(CardModel(try json("""
        {"card_id":"c_1","kind":"weekly","task_id":null,"prompt":"p","options":[{"id":"accept","label":"认可"}],
         "status":"open","answered_via":null,"free_text":true,"action_id":null,"examples":["entry:12","draft:3"]}
        """)))
    #expect(c.freeText && c.actionId == nil && c.examples == ["entry:12", "draft:3"])
    let send = try #require(CardModel(try json("""
        {"card_id":"c_2","kind":"mail_send","task_id":"t_1","prompt":"p","options":[],"status":"open",
         "answered_via":null,"free_text":false,"action_id":7,"examples":null}
        """)))
    #expect(send.actionId == 7 && !send.freeText)
}

@Test func oldCardPayloadStillParses() throws {
    let c = try #require(CardModel(try json("""
        {"card_id":"c_3","kind":"task_question","task_id":"t_1","prompt":"p","options":[],"status":"open","answered_via":null}
        """)))
    #expect(!c.freeText && c.actionId == nil && c.examples == nil)
}

@Test func connectorItemParses() throws {
    let k = try #require(ConnectorItem(try json("""
        {"id":"k_00000001","title":"notion","name":"x/notion","source":"npm","package":"p","version":"1.0.0",
         "drawer":"personal","status":"installed",
         "secrets":[{"name":"TOKEN","description":"t","required":true,"filled":false}],
         "functions":[{"name":"delete_page","description":"Delete","suggested_tier":3,"tier":null,"floor":3}]}
        """)))
    #expect(k.secrets.first?.filled == false && k.functions.first?.floor == 3 && k.functions.first?.tier == nil)
}

@Test func ledgerAndDetailParse() throws {
    let item = try #require(LedgerItem(try json("""
        {"id":7,"kind":"mail_send","task_id":"t_1","drawer":"personal","status":"ok","at":"2026-11-21T03:00:00Z",
         "summary":"发信《报价》给 a@x.com","card_id":"c_2"}
        """)))
    #expect(item.id == 7 && item.summary.contains("报价"))
    let d = try #require(ActionDetail(try json("""
        {"id":7,"kind":"mail_send","status":"ok","receipt":"250","content":{"to":["a@x.com"],"subject":"报价","body":"全文"},
         "approvals":[{"card_id":"c_2","status":"used","decided_via":"feishu","approved_at":"2026-11-21T02:59:00Z","void_reason":null}]}
        """)))
    #expect(d.approvals.first?.decidedVia == "feishu" && d.content["body"]?.stringValue == "全文")
}

@Test func weeklyLastAndLetGoParse() throws {
    let w = try #require(WeeklyLast(try json("""
        {"runs":[{"drawer":"personal","week":"2026-W47","status":"done","counts":{"updated":1,"merged":2,"notes":0,"refs":3},
                  "finished_at":"2026-11-22T12:05:00Z"}],
         "changes":[{"id":5,"n":1,"text":"合并了记忆：…","undone":false}],"cards":[]}
        """)))
    #expect(w.runs.first?.counts["merged"] == 2 && w.changes.first?.n == 1)

    let lg = try #require(LetGoItem(try json("""
        {"id":"lg_11111111","drawer":"personal","scene":"邮件 · 供应商 · 请求 · en","status":"active","decided_at":"2026-11-20T00:00:00Z"}
        """)))
    #expect(lg.id == "lg_11111111" && lg.status == "active")
}

@Test func clientStoreStage3RoundTrips() async {
    let store = ClientStore { method, params in
        switch method {
        case "action.detail":
            return .object([
                "id": params["action_id"] ?? .int(0),
                "kind": .string("file_write"),
                "status": .string("ok"),
                "receipt": .string("{\"written\":[\"/tmp/a\"]}"),
                "content": .object(["items": .array([])]),
                "approvals": .array([]),
            ])
        case "ledger.list":
            return .object(["items": .array([])])
        case "writeback.undo":
            return .object(["restored": .array([.string("/tmp/a")]), "skipped": .array([])])
        case "letgo.list":
            return .object(["items": .array([])])
        case "letgo.revoke", "connectors.set_tier", "connectors.remove":
            return .object(["ok": .bool(true)])
        case "connectors.list":
            return .object(["items": .array([])])
        case "connectors.set_secret":
            return .object(["ok": .bool(true), "authorize_card": .string("c_auth")])
        case "weekly.last":
            return .object(["runs": .array([]), "changes": .array([]), "cards": .array([])])
        case "weekly.undo":
            return .object(["result": .string("undone")])
        case "card.answer":
            #expect(params["option_id"] == .string("__text__"))
            return .object(["accepted": .bool(true), "already_via": .null])
        default:
            return .object([:])
        }
    }

    let detail = await store.actionDetail(7)
    #expect(detail?.kind == "file_write")
    #expect(await store.ledger(since: nil, drawer: nil).isEmpty)
    let wb = await store.undoWriteback(7)
    #expect(wb?.restored == ["/tmp/a"])
    #expect(await store.letGoList().isEmpty)
    #expect(await store.revokeLetGo("lg_1"))
    #expect(await store.connectors().isEmpty)
    let sec = await store.setConnectorSecret(id: "k_1", name: "TOK", value: "abc")
    #expect(sec.ok && sec.authorizeCard == "c_auth")
    #expect(await store.setConnectorTier(id: "k_1", function: "fn", tier: 2))
    #expect(await store.removeConnector("k_1"))
    #expect(await store.weeklyLast(drawer: nil)?.runs.isEmpty == true)
    #expect(await store.undoTidy(5) == "undone")
    #expect(await store.answerCard("c_1", text: "改一下"))
}
