import Foundation

public struct HelperFailure: Error {
    public let code: String
    public let detail: String
    public init(_ code: String, _ detail: String = "") { self.code = code; self.detail = detail }
}

public final class TokenGate: @unchecked Sendable {
    private let lock = NSRecursiveLock()
    private var token: String?
    private var epoch: UInt64 = 0
    public init() {}
    public func set(_ value: String) { lock.lock(); defer { lock.unlock() }; epoch &+= 1; token = value.isEmpty ? nil : value }
    public func revoke() { lock.lock(); defer { lock.unlock() }; epoch &+= 1; token = nil }
    public var generation: UInt64 { lock.lock(); defer { lock.unlock() }; return epoch }
    public func admits(_ value: String?) -> Bool {
        lock.lock(); defer { lock.unlock() }
        return token != nil && token == value
    }
    /// Revoke cannot return in the gap between checking and posting an event.
    public func withLock<T>(_ body: () throws -> T) rethrows -> T {
        lock.lock(); defer { lock.unlock() }; return try body()
    }
}

public final class HumanClock: @unchecked Sendable {
    private let lock = NSLock()
    private var last: TimeInterval?
    private let now: () -> TimeInterval
    public let grace: TimeInterval
    public init(grace: TimeInterval = 5, now: @escaping () -> TimeInterval = { ProcessInfo.processInfo.systemUptime }) {
        self.grace = grace; self.now = now
    }
    public func noteHuman(at time: TimeInterval? = nil) {
        lock.lock(); defer { lock.unlock() }; last = time ?? now()
    }
    public func idleSeconds() -> TimeInterval {
        lock.lock(); defer { lock.unlock() }; return last.map { max(0, now() - $0) } ?? 1e12
    }
    public func humanActive() -> Bool { idleSeconds() < grace }
}

public let screenOps: Set<String> = ["click", "type", "key", "scroll", "drag", "move", "choose_file", "save_to", "open_app"]
public func gate(op: String, token: String?, tokens: TokenGate, human: HumanClock) -> String? {
    guard screenOps.contains(op) else { return nil }
    if !tokens.admits(token) { return "stale_token" }
    if human.humanActive() { return "human_active" }
    return nil
}
public func gateStep(op: String, token: String?, tokens: TokenGate, human: HumanClock, sentAny: Bool) -> String? {
    guard let code = gate(op: op, token: token, tokens: tokens, human: human) else { return nil }
    return sentAny ? "interrupted" : code
}

/// One request's event accounting. Matching releases are cleanup, never a fresh
/// action. A failed guard after any native write is always an uncertain result.
public final class InputLease {
    private let op: String, token: String?
    private let tokens: TokenGate, human: HumanClock
    private let generation: UInt64
    public private(set) var sentAny = false
    public init(op: String, token: String?, tokens: TokenGate, human: HumanClock, generation: UInt64? = nil) {
        self.op = op; self.token = token; self.tokens = tokens; self.human = human
        self.generation = generation ?? tokens.generation
    }
    public func perform(cleanup: Bool = false, _ send: () throws -> Void) throws {
        try tokens.withLock {
            if !cleanup || !sentAny {
                try check()
            }
            // A native call that throws may nevertheless have changed the UI.
            sentAny = true
            try send()
        }
    }
    public func check() throws {
        if generation != tokens.generation { throw HelperFailure(sentAny ? "interrupted" : "stale_token", "stale_token") }
        if let cause = gate(op: op, token: token, tokens: tokens, human: human) {
            throw HelperFailure(sentAny ? "interrupted" : cause, cause)
        }
    }

    /// An ordinary dispatch error after a write is uncertain, independently of
    /// interruption by a human or revocation of the lease.
    public func dispatchFailure(_ error: HelperFailure) -> HelperFailure {
        guard sentAny, error.code != "interrupted" else { return error }
        return HelperFailure("failed", error.detail)
    }
}
