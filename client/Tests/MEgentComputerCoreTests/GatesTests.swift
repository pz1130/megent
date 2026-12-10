import Foundation
import Testing
@testable import MEgentComputerCore

@Test func gateRequiresCurrentTokenAndQuietHuman() {
    let tokens = TokenGate(), human = HumanClock(now: { 100 })
    tokens.set("a")
    #expect(gate(op: "click", token: "b", tokens: tokens, human: human) == "stale_token")
    #expect(gate(op: "click", token: "a", tokens: tokens, human: human) == nil)
    #expect(gate(op: "windows", token: nil, tokens: tokens, human: human) == nil)
    human.noteHuman(at: 98)
    #expect(gateStep(op: "type", token: "a", tokens: tokens, human: human, sentAny: false) == "human_active")
    #expect(gateStep(op: "type", token: "a", tokens: tokens, human: human, sentAny: true) == "interrupted")
}

@Test func revokeStopsSubsequentEventsButReleasesPressedKeys() throws {
    let tokens = TokenGate(), human = HumanClock()
    tokens.set("a")
    let lease = InputLease(op: "drag", token: "a", tokens: tokens, human: human)
    var events: [String] = []
    try lease.perform { events.append("down") }
    tokens.revoke()
    do { try lease.perform { events.append("move") }; Issue.record("revoked event escaped") }
    catch let e as HelperFailure { #expect(e.code == "interrupted") }
    try lease.perform(cleanup: true) { events.append("up") }
    #expect(events == ["down", "up"])
}

@Test func revokedGenerationCannotBeRevivedByReissuingSameToken() throws {
    let tokens = TokenGate(), human = HumanClock()
    tokens.set("same")
    let lease = InputLease(op: "type", token: "same", tokens: tokens, human: human)
    tokens.revoke(); tokens.set("same")
    do { try lease.perform {}; Issue.record("old session revived") }
    catch let e as HelperFailure { #expect(e.code == "stale_token") }
}

@Test func queuedRequestCannotAdoptANewerGeneration() {
    let tokens = TokenGate(), human = HumanClock()
    tokens.set("same")
    let receivedGeneration = tokens.generation
    tokens.revoke(); tokens.set("same")
    let lease = InputLease(op: "type", token: "same", tokens: tokens, human: human, generation: receivedGeneration)
    do { try lease.perform {}; Issue.record("queued event adopted a new generation") }
    catch let e as HelperFailure { #expect(e.code == "stale_token") }
    catch { Issue.record(error) }
}

@Test func recentHumanInputInterruptsRunningAction() throws {
    let tokens = TokenGate(), human = HumanClock()
    tokens.set("a")
    let lease = InputLease(op: "type", token: "a", tokens: tokens, human: human)
    try lease.perform {}
    human.noteHuman()
    do { try lease.perform {}; Issue.record("human input ignored") }
    catch let e as HelperFailure { #expect(e.code == "interrupted") }
}

@Test func freshLeaseCannotSendEvenCleanupWithoutToken() {
    let lease = InputLease(op: "key", token: nil, tokens: TokenGate(), human: HumanClock())
    do { try lease.perform(cleanup: true) {}; Issue.record("unguarded cleanup escaped") }
    catch let e as HelperFailure { #expect(e.code == "stale_token") }
    catch { Issue.record(error) }
}

@Test func windowTargetRequiresSameOwnerProcessAndGeometry() {
    let expected: [String: Any] = [
        "id": 7, "pid": 8, "process_start": "first", "bundle_id": "app", "title": "Page",
        "layer": "normal", "owner": NSNull(), "x": 10, "y": 20, "w": 30, "h": 40, "z": 1,
    ]
    #expect(TargetMatch.window(expected, expected))
    for (field, value): (String, Any) in [
        ("id", 70), ("pid", 80), ("process_start", "new process"), ("x", 12), ("bundle_id", "another.app"),
    ] {
        var changed = expected
        changed[field] = value
        #expect(!TargetMatch.window(expected, changed))
    }
    var missing = expected
    missing["process_start"] = nil
    #expect(!TargetMatch.window(missing, expected))
}

@Test func elementTargetRejectsChangedControlAndBoundAddress() {
    var expected: [String: Any] = [
        "identity": "control-a", "window_id": 7, "role": "textfield", "label": "address", "x": 10,
        "y": 20, "w": 30, "h": 40, "editable": true, "multiline": false, "default_button": false,
        "address_bar": true, "value": "https://allowed.example",
    ]
    #expect(TargetMatch.element(expected, expected))
    var changed = expected
    changed["identity"] = "control-b"
    #expect(!TargetMatch.element(expected, changed))
    changed = expected
    changed["value"] = "https://another.example"
    #expect(!TargetMatch.element(expected, changed))
    #expect(TargetMatch.element(expected, changed, afterTyping: true))
    changed["identity"] = "other"
    #expect(!TargetMatch.element(expected, changed, afterTyping: true))
    changed["identity"] = expected["identity"]
    expected["value"] = ""
    #expect(!TargetMatch.element(expected, changed))
    #expect(!TargetMatch.element(nil, changed))
}

@Test func panelTargetsRequireSameDialogWithinWindow() {
    let expected: [String: Any] = ["kind": "save", "window_id": 7, "owner": 7, "identity": "dialog-a"]
    var changed = expected
    changed["identity"] = "dialog-b"
    #expect(TargetMatch.panel(expected, expected))
    #expect(!TargetMatch.panel(expected, changed))
    changed = expected
    changed["kind"] = "open"
    #expect(!TargetMatch.panel(expected, changed))
}

@Test func dispatchClassificationDistinguishesTargetDriftFromHumanInput() throws {
    let tokens = TokenGate(), human = HumanClock()
    tokens.set("a")
    let lease = InputLease(op: "click", token: "a", tokens: tokens, human: human)
    let drift = HelperFailure("not_found", "pointer target element changed")
    #expect(lease.dispatchFailure(drift).code == "not_found")
    try lease.perform {}
    let partial = lease.dispatchFailure(drift)
    #expect(partial.code == "failed")
    #expect(partial.detail == drift.detail)
    human.noteHuman()
    do {
        try lease.perform {}
        Issue.record("native write escaped human interruption")
    } catch let error as HelperFailure {
        let reply = lease.dispatchFailure(error)
        #expect(reply.code == "interrupted")
        #expect(reply.detail == "human_active")
    }
    tokens.revoke()
    do {
        try lease.check()
        Issue.record("revoked lease was accepted")
    } catch let error as HelperFailure {
        let reply = lease.dispatchFailure(error)
        #expect(reply.code == "interrupted")
        #expect(reply.detail == "stale_token")
    }
}
