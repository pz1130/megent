import CoreGraphics
import Testing
@testable import OCUInput
@testable import MEgentComputerCore

enum Stopped: Error { case stop }

@Test func unicodeChunksPreserveChineseAndEmoji() {
    let text = String(repeating: "中文👩🏽‍💻é", count: 30)
    let chunks = OCUInputDriver.keyboardUnicodeChunks(for: text)
    #expect(chunks.count > 1)
    #expect(chunks.map { String(decoding: $0, as: UTF16.self) }.joined() == text)
    #expect(chunks.allSatisfy { $0.count <= 64 })
}

@Test func dragReleasesAtLastSentPointAfterInterruption() {
    var events: [(CGEventType, CGPoint, Bool)] = []
    let input = OCUInputDriver(emit: { event, _, cleanup in
        if event.type == .leftMouseDragged && events.filter({ $0.0 == .leftMouseDragged }).count == 2 { throw Stopped.stop }
        events.append((event.type, event.location, cleanup))
    }, pause: { _ in }, gestureNumber: { 42 })
    #expect(throws: Stopped.self) { try input.drag(x1: 20, y1: 30, x2: 200, y2: 200) }
    #expect(events.last?.0 == .leftMouseUp)
    #expect(events.last?.2 == true)
    #expect(events.last?.1 == events.dropLast().last?.1)
}

@Test func keyFailureReleasesOnlyModifiersAlreadyPressed() {
    var events: [(CGEventType, CGKeyCode, Bool)] = []
    let input = OCUInputDriver(emit: { event, _, cleanup in
        let code = CGKeyCode(event.getIntegerValueField(.keyboardEventKeycode))
        if !cleanup && events.count == 1 { throw Stopped.stop }
        events.append((event.type, code, cleanup))
    }, pause: { _ in })
    #expect(throws: Stopped.self) { try input.pressKey("cmd+shift+a", pid: 1) }
    #expect(events.count == 2)
    // CGEvent represents modifier transitions as flagsChanged on macOS.
    #expect([CGEventType.keyDown, .flagsChanged].contains(events[0].0))
    #expect([CGEventType.keyUp, .flagsChanged].contains(events[1].0))
    #expect(events[0].1 == events[1].1 && events[1].2)
}

@Test func multiClickUsesProgressiveClickState() throws {
    var states: [Int64] = []
    let input = OCUInputDriver(emit: { e, _, _ in
        if e.type == .leftMouseDown { states.append(e.getIntegerValueField(.mouseEventClickState)) }
    }, pause: { _ in })
    try input.click(x: 20, y: 30, button: "left", count: 2)
    #expect(states == [1, 2])
}

@Test func unsupportedKeySendsNothing() {
    var sent = false
    let input = OCUInputDriver(emit: { _, _, _ in sent = true }, pause: { _ in })
    #expect(throws: (any Error).self) { try input.pressKey("cmd+not-a-key", pid: 1) }
    #expect(!sent)
}

@Test func nativeTextEmitterStopsAfterRevocationBetweenChunks() {
    let tokens = TokenGate(), human = HumanClock()
    tokens.set("a")
    let lease = InputLease(op: "type", token: "a", tokens: tokens, human: human)
    var cleanups: [Bool] = []
    let input = OCUInputDriver(emit: { _, _, cleanup in
        try lease.perform(cleanup: cleanup) {
            cleanups.append(cleanup)
            if !cleanup { tokens.revoke() }
        }
    }, pause: { _ in })
    do { try input.typeText(String(repeating: "中文👩🏽‍💻", count: 40), pid: 1); Issue.record("continued after revocation") }
    catch let e as HelperFailure { #expect(e.code == "interrupted") }
    catch { Issue.record(error) }
    #expect(cleanups == [false, true]) // first key-down + matching release, no second chunk
}

@Test func nativeClickEmitterWithStaleTokenSendsZeroEvents() {
    let tokens = TokenGate(), human = HumanClock()
    tokens.set("new")
    let lease = InputLease(op: "click", token: "old", tokens: tokens, human: human)
    var sent = false
    let input = OCUInputDriver(emit: { _, _, cleanup in
        try lease.perform(cleanup: cleanup) { sent = true }
    }, pause: { _ in })
    do { try input.click(x: 20, y: 20, button: "left", count: 1); Issue.record("stale click escaped") }
    catch let e as HelperFailure { #expect(e.code == "stale_token") }
    catch { Issue.record(error) }
    #expect(!sent)
}

@Test func typedChunksRecheckInitialValueAndStableIdentity() throws {
    let longText = String(repeating: "界", count: 130)
    let expected: [String: Any] = [
        "identity": "editor", "window_id": 1, "role": "textfield", "label": "editor",
        "x": 1, "y": 1, "w": 100, "h": 40, "editable": true, "multiline": false,
        "default_button": false, "address_bar": false, "value": "previous text",
    ]
    func run(original: String, live: String, replaceControl: Bool) -> Int {
        var snapshot = expected, observed = expected
        snapshot["value"] = original
        observed["value"] = live
        var chunks = 0
        let input = OCUInputDriver(emit: { _, _, cleanup in
            if cleanup { return }
            guard TargetMatch.element(snapshot, observed, afterTyping: chunks > 0) else { throw Stopped.stop }
            chunks += 1
            observed["value"] = "text after chunk \(chunks)"
            if replaceControl { observed["identity"] = "different editor" }
        }, pause: { _ in })
        try? input.typeText(longText, pid: 1)
        return chunks
    }
    #expect(run(original: "old", live: "old", replaceControl: false) == 3)
    #expect(run(original: "", live: "unexpected edit", replaceControl: false) == 0)
    #expect(run(original: "old", live: "old", replaceControl: true) == 1)
}
