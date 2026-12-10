// Adapted from iFurySt/open-computer-use, MIT, Copyright (c) 2026 Leo.
// See Vendor/open-computer-use/README.md for the pinned revision and changes.
import CoreGraphics
import Foundation

// Error names used by the upstream key parser.
enum ComputerUseError: Error {
    case invalidArguments(String)
    case message(String)
}

/// Emits one native event at a time. The caller MUST enforce its lease inside
/// `emit`, immediately before posting. Cleanup releases are marked separately:
/// a revoked action must still release its own pressed keys/buttons.
public final class OCUInputDriver {
    public typealias Emitter = (CGEvent, pid_t?, Bool) throws -> Void
    private let emit: Emitter
    private let pause: (TimeInterval) -> Void
    private let gestureNumber: () -> Int64?
    public init(emit: @escaping Emitter, pause: @escaping (TimeInterval) -> Void = { Thread.sleep(forTimeInterval: $0) },
                gestureNumber: (() -> Int64?)? = nil) {
        self.emit = emit
        self.pause = pause
        self.gestureNumber = gestureNumber ?? Self.dragGestureEventNumber
    }

    public func move(x: Double, y: Double) throws {
        try mouse(.mouseMoved, CGPoint(x: x, y: y))
    }

    public func click(x: Double, y: Double, button: String, count: Int) throws {
        guard ["left", "right"].contains(button), (1...2).contains(count) else {
            throw ComputerUseError.invalidArguments("unsupported click")
        }
        let point = CGPoint(x: x, y: y)
        let cgButton: CGMouseButton = button == "left" ? .left : .right
        let down: CGEventType = button == "left" ? .leftMouseDown : .rightMouseDown
        let up: CGEventType = button == "left" ? .leftMouseUp : .rightMouseUp
        for index in 1...count {
            try mouse(.mouseMoved, point)
            let release = try mouseEvent(up, point, cgButton, index)
            try emit(try mouseEvent(down, point, cgButton, index), nil, false)
            defer { try? emit(release, nil, true) }
            pause(0.03)
        }
    }

    public func scroll(x: Double, y: Double, dx: Int32, dy: Int32) throws {
        guard let event = CGEvent(scrollWheelEvent2Source: nil, units: .pixel, wheelCount: 2,
                                  wheel1: dy, wheel2: dx, wheel3: 0) else {
            throw ComputerUseError.message("cannot allocate scroll event")
        }
        event.location = CGPoint(x: x, y: y)
        try emit(event, nil, false)
    }

    public func drag(x1: Double, y1: Double, x2: Double, y2: Double) throws {
        let start = CGPoint(x: x1, y: y1), end = CGPoint(x: x2, y: y2)
        let gesture = gestureNumber()
        let release = try mouseEvent(.leftMouseUp, start, .left, 1)
        Self.dragFields(release, delta: nil, number: gesture)
        try mouse(.mouseMoved, start)
        let down = try mouseEvent(.leftMouseDown, start, .left, 1)
        Self.dragFields(down, delta: nil, number: gesture)
        try emit(down, nil, false)
        defer { try? emit(release, nil, true) }
        pause(0.05)
        var previous = start
        let steps = Self.dragStepCount(from: start, to: end)
        for step in 1...steps {
            let t = CGFloat(step) / CGFloat(steps)
            let point = CGPoint(x: start.x + (end.x - start.x) * t, y: start.y + (end.y - start.y) * t)
            let event = try mouseEvent(.leftMouseDragged, point, .left, 1)
            Self.dragFields(event, delta: CGSize(width: point.x - previous.x, height: point.y - previous.y), number: gesture)
            try emit(event, nil, false)
            release.location = point
            previous = point
            pause(0.03)
        }
    }

    public func typeText(_ text: String, pid: pid_t) throws {
        for chunk in Self.keyboardUnicodeChunks(for: text) {
            let down = try keyboard(0, true), up = try keyboard(0, false)
            chunk.withUnsafeBufferPointer { buffer in
                down.keyboardSetUnicodeString(stringLength: buffer.count, unicodeString: buffer.baseAddress!)
                up.keyboardSetUnicodeString(stringLength: buffer.count, unicodeString: buffer.baseAddress!)
            }
            try emit(down, pid, false)
            // Only the matching key-up is allowed after revocation.
            try emit(up, pid, true)
            pause(0.01)
        }
    }

    public func pressKey(_ spec: String, pid: pid_t) throws {
        let parsed = try KeyPressParser.parse(spec)
        // Allocate every release before sending anything.
        let mods = try parsed.modifiers.map { ($0, try keyboard($0.keyCode, true), try keyboard($0.keyCode, false)) }
        let down = try keyboard(parsed.keyCode, true), up = try keyboard(parsed.keyCode, false)
        var pressed: [(CGEvent, CGEventFlags)] = []
        var flags: CGEventFlags = []
        defer {
            for (release, remaining) in pressed.reversed() {
                release.flags = remaining
                try? emit(release, pid, true)
            }
        }
        for (modifier, event, release) in mods {
            flags.insert(modifier.flag)
            event.flags = flags
            try emit(event, pid, false)
            pressed.append((release, flags.subtracting(modifier.flag)))
        }
        down.flags = flags; up.flags = flags
        try emit(down, pid, false)
        try emit(up, pid, true)
        pause(0.05)
    }

    // Upstream algorithm keeps a grapheme (including surrogate pairs/ZWJ emoji)
    // intact even when it alone exceeds the nominal 64 UTF-16 unit limit.
    public static func keyboardUnicodeChunks(for text: String, maxUTF16Units: Int = 64) -> [[UniChar]] {
        precondition(maxUTF16Units > 0)
        var chunks: [[UniChar]] = [], current: [UniChar] = []
        for character in text {
            let units = Array(String(character).utf16)
            if !current.isEmpty, current.count + units.count > maxUTF16Units {
                chunks.append(current); current.removeAll(keepingCapacity: true)
            }
            current.append(contentsOf: units)
        }
        if !current.isEmpty { chunks.append(current) }
        return chunks
    }

    public static func dragStepCount(from start: CGPoint, to end: CGPoint) -> Int {
        min(max(Int((hypot(end.x - start.x, end.y - start.y) / 4).rounded(.up)), 10), 60)
    }
    private static func dragGestureEventNumber() -> Int64? {
        guard ProcessInfo.processInfo.operatingSystemVersion.majorVersion >= 26 else { return nil }
        return [.leftMouseDown, .rightMouseDown, .otherMouseDown].reduce(Int64(1)) {
            $0 + Int64(CGEventSource.counterForEventType(.hidSystemState, eventType: $1))
        }
    }
    private static func dragFields(_ event: CGEvent, delta: CGSize?, number: Int64?) {
        event.flags = []
        if let number { event.setIntegerValueField(.mouseEventNumber, value: number) }
        guard let delta else { return }
        let dx = Int64(delta.width.rounded()), dy = Int64(delta.height.rounded())
        event.setIntegerValueField(.mouseEventDeltaX, value: dx)
        event.setIntegerValueField(.mouseEventDeltaY, value: dy)
        event.setDoubleValueField(.mouseEventDeltaX, value: Double(dx))
        event.setDoubleValueField(.mouseEventDeltaY, value: Double(dy))
    }
    private func mouseEvent(_ type: CGEventType, _ point: CGPoint, _ button: CGMouseButton = .left, _ count: Int = 1) throws -> CGEvent {
        guard let event = CGEvent(mouseEventSource: nil, mouseType: type, mouseCursorPosition: point, mouseButton: button) else {
            throw ComputerUseError.message("cannot allocate mouse event")
        }
        event.setIntegerValueField(.mouseEventClickState, value: Int64(count))
        return event
    }
    private func mouse(_ type: CGEventType, _ point: CGPoint) throws {
        try emit(try mouseEvent(type, point), nil, false)
        pause(0.03)
    }
    private func keyboard(_ code: CGKeyCode, _ down: Bool) throws -> CGEvent {
        guard let event = CGEvent(keyboardEventSource: nil, virtualKey: code, keyDown: down) else {
            throw ComputerUseError.message("cannot allocate keyboard event")
        }
        return event
    }
}
