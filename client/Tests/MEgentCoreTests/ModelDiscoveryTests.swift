import Testing
@testable import MEgentCore

@Suite("ModelDiscovery")
struct ModelDiscoveryTests {
    @Test func parsesDiscoveredModelsAndCapabilities() {
        let payload: JSONValue = .object([
            "models": .array([
                .object([
                    "id": .string("claude-sonnet-4-5-20250929"),
                    "display_name": .string("Claude Sonnet 4.5"),
                    "context_length": .int(200_000),
                    "capabilities": .array([.string("thinking"), .string("tools"), .string("vision"), .string("pdf"), .string("unknown_cap")]),
                ]),
                .object([
                    "id": .string("gemini-2.5-pro"),
                    "context_length": .int(1_048_576),
                    "capabilities": .array([.string("thinking"), .string("audio"), .string("web_search")]),
                ]),
            ]),
            "error": .null,
        ])
        let res = ModelDiscoveryResult.parse(payload)
        #expect(res.error == nil)
        #expect(res.models.count == 2)
        #expect(res.models[0].id == "claude-sonnet-4-5-20250929")
        #expect(res.models[0].displayName == "Claude Sonnet 4.5")
        #expect(res.models[0].contextBadge == "200K")
        #expect(res.models[0].capabilities == [.thinking, .tools, .vision, .pdf])
        #expect(res.models[1].capabilities == [.thinking, .audio, .webSearch])
        #expect(res.models[1].contextBadge == "1.0M")
    }

    @Test func parsesErrorPayload() {
        let payload: JSONValue = .object([
            "models": .array([]),
            "error": .string("HTTP 401: invalid api key"),
        ])
        let res = ModelDiscoveryResult.parse(payload)
        #expect(res.models.isEmpty)
        #expect(res.error == "HTTP 401: invalid api key")
    }

    @Test func togglesModelInCommaSeparatedListRespectingMaxCount() {
        let added = ModelDiscoveryResult.toggling("claude-opus-4-6", in: "claude-sonnet-4-5")
        #expect(added == "claude-sonnet-4-5, claude-opus-4-6")

        let removed = ModelDiscoveryResult.toggling("claude-sonnet-4-5", in: added)
        #expect(removed == "claude-opus-4-6")

        let capped = ModelDiscoveryResult.toggling("m3", in: "m1, m2", maxCount: 2)
        #expect(capped == "m1, m2")
    }
}
