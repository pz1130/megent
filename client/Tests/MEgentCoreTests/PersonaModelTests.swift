import Foundation
import Testing
@testable import MEgentCore

private func json(_ text: String) throws -> JSONValue {
    try JSONDecoder().decode(JSONValue.self, from: Data(text.utf8))
}

@Test func personaParsesAndRejectsMissingFields() throws {
    let raw = try json("""
        {"id":"pe_me","name":"你","about":"","position":0,"share_work":false,
         "is_me":true,"first":true,"counts":{"memory":12,"habits":3}}
        """)
    let p = try #require(Persona(raw))
    #expect(p.id == "pe_me")
    #expect(p.name == "你")
    #expect(p.about == "")
    #expect(p.position == 0)
    #expect(p.shareWork == false)
    #expect(p.isMe == true)
    #expect(p.first == true)
    #expect(p.memoryCount == 12)
    #expect(p.habitCount == 3)

    let missingCounts = try json("""
        {"id":"pe_1","name":"小王","about":"助理","position":1,"share_work":true,
         "is_me":false,"first":false}
        """)
    #expect(Persona(missingCounts) == nil)

    let missingName = try json("""
        {"id":"pe_1","about":"","position":1,"share_work":false,
         "is_me":false,"first":false,"counts":{"memory":0,"habits":0}}
        """)
    #expect(Persona(missingName) == nil)
}

@Test func copyMeStatusParsesPersonaId() throws {
    let active = try #require(CopyMeStatus(try json(#"{"active":true,"persona_id":"pe_abcd1234"}"#)))
    #expect(active.active == true)
    #expect(active.personaId == "pe_abcd1234")

    let inactive = try #require(CopyMeStatus(try json(#"{"active":false,"persona_id":null}"#)))
    #expect(inactive.active == false)
    #expect(inactive.personaId == nil)

    let legacy = try #require(CopyMeStatus(try json(#"{"active":false}"#)))
    #expect(legacy.active == false)
    #expect(legacy.personaId == nil)
}

@Test func convRowParsesPersonaId() throws {
    let row = try #require(ConvRow(try json("""
        {"id":"t:t_1","kind":"task","title":"小王 · 回邮件","state_text":"在做","waiting":null,"drawer":"work",
         "last_at":"2026-11-24T08:00:00Z","ended":false,"task_ids":["t_1"],"latest_task":"t_1",
         "persona_id":"pe_abcd1234"}
        """)))
    #expect(row.personaId == "pe_abcd1234")
}

@Test func clientStoreLoadsAndReloadsPersonasOnPush() async throws {
    let counter = Counter()
    let store = ClientStore(call: { m, _ in
        switch m {
        case "home.get":
            return testHome(["copyme": .object(["active": .bool(true), "persona_id": .string("pe_me")])])
        case "chat.list":
            return .array([])
        case "persona.list":
            let k = await counter.next(m)
            if k == 1 {
                return .object(["personas": .array([
                    .object(["id": .string("pe_me"), "name": .string("你"), "about": .string(""),
                             "position": .int(0), "share_work": .bool(false), "is_me": .bool(true), "first": .bool(true),
                             "counts": .object(["memory": .int(5), "habits": .int(2)])]),
                ])])
            }
            return .object(["personas": .array([
                .object(["id": .string("pe_w"), "name": .string("小王"), "about": .string("助理"),
                         "position": .int(0), "share_work": .bool(true), "is_me": .bool(false), "first": .bool(true),
                         "counts": .object(["memory": .int(1), "habits": .int(0)])]),
                .object(["id": .string("pe_me"), "name": .string("你"), "about": .string(""),
                         "position": .int(1), "share_work": .bool(false), "is_me": .bool(true), "first": .bool(false),
                         "counts": .object(["memory": .int(5), "habits": .int(2)])]),
            ])])
        default:
            return .object([:])
        }
    })
    try await store.connected()
    #expect(await store.personas.map(\.id) == ["pe_me"])
    #expect(await store.firstPersona?.id == "pe_me")
    #expect(await store.copyMePersonaId == "pe_me")

    await store.receive(RPCNotification(method: "personas.changed", params: [:]))
    #expect(await store.personas.map(\.id) == ["pe_w", "pe_me"])
    #expect(await store.firstPersona?.id == "pe_w")
}
